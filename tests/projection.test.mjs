// Synthetic documents: web and CLI must project the same current text.
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import JSZip from 'jszip';
import {DocxRaySDK} from '../web/sdk.mjs';
import pythonRunner from './python.cjs';

const MC = 'http://schemas.openxmlformats.org/markup-compatibility/2006';
const run = text => `<w:r><w:t>${text}</w:t></w:r>`;
const box = text => `<w:txbxContent><w:p>${run(text)}</w:p></w:txbxContent>`;
async function fixture(update) {
  const zip = await JSZip.loadAsync(readFileSync('public/sample.docx'));
  await update(zip);
  return zip.generateAsync({type:'nodebuffer'});
}
const body = (zip, ns, content) => zip.file('word/document.xml', `<w:document xmlns:w="${ns}" xmlns:mc="${MC}"><w:body>${content}</w:body></w:document>`);
async function inspectBoth(bytes) {
  const web = await new DocxRaySDK().inspect(bytes);
  const cli = pythonRunner.spawnPythonSync(['-c','import sys,json; from xray_docx.service import inspect_docx; print(json.dumps(inspect_docx(sys.stdin.buffer.read())))'],{input:bytes,maxBuffer:10_000_000});
  assert.equal(cli.status,0,cli.stderr.toString());
  return [web,JSON.parse(cli.stdout)];
}

for (const ns of ['http://schemas.openxmlformats.org/wordprocessingml/2006/main','http://purl.oclc.org/ooxml/wordprocessingml/main']) {
  test(`tab stop definitions are not text, while tab characters are (${ns})`, async () => {
    const stops = '<w:tabs><w:tab w:val="left" w:pos="720"/><w:tab w:val="right" w:pos="9000"/></w:tabs>';
    const bytes = await fixture(zip => body(zip,ns,`<w:p><w:pPr>${stops}<w:pPrChange w:id="1"><w:pPr>${stops}</w:pPr></w:pPrChange></w:pPr>${run('Title')}<w:r><w:tab/><w:t>3</w:t><w:ptab/></w:r></w:p>`));
    for (const result of await inspectBoth(bytes)) {
      assert.deepEqual(result.paragraphs.map(p=>p.text),['Title\t3\t']);
      assert.equal(result.revisions[0].text,'');
    }
  });

  test(`text box fallbacks do not repeat their choice content (${ns})`, async () => {
    const alternate = `<mc:AlternateContent><mc:Choice Requires="wps">${run('Inline')}${box('Box')}</mc:Choice><mc:Fallback>${run('Inline')}${box('Box')}</mc:Fallback></mc:AlternateContent>`;
    const only = `<mc:AlternateContent><mc:Fallback>${run('Only fallback')}${box('Fallback box')}</mc:Fallback></mc:AlternateContent>`;
    const bytes = await fixture(zip => body(zip,ns,`<w:p>${alternate}</w:p><w:p>${only}</w:p><w:ins w:id="1"><w:p>${alternate}</w:p></w:ins>`));
    for (const result of await inspectBoth(bytes)) {
      assert.deepEqual(result.paragraphs.map(p=>p.text),['Inline','Box','','Only fallback','Fallback box','Inline','Box','']);
      assert.equal(result.revisions[0].text,'Inline\nBox');
    }
  });
}

test('unusable internal relationship targets are listed instead of rejecting the document', async () => {
  const targets = ['../../escape.xml','file:///C:/image.png','..\\image.png','','missing.xml','styles.xml'];
  const bytes = await fixture(async zip => {
    const path = 'word/_rels/document.xml.rels';
    zip.file(path,(await zip.file(path).async('string')).replace('</Relationships>',targets.map((target,i)=>`<Relationship Id="bad${i}" Type="urn:x/image" Target="${target}"/>`).join('')+'</Relationships>'));
  });
  for (const result of await inspectBoth(bytes)) {
    const added = result.relationships.filter(rel=>/^bad/.test(rel.id));
    assert.deepEqual(added.map(rel=>[rel.resolved,rel.exists]),[[null,false],[null,false],[null,false],['word',false],['word/missing.xml',false],['word/styles.xml',true]]);
    assert.ok(result.warnings.some(warning=>/targets are invalid or missing/.test(warning)));
  }
});

test('a main document relationship that escapes the package is rejected in any order', async () => {
  const valid = /<Relationship [^>]*Target="word\/document.xml"[^>]*>/;
  const orders = [(bad) => bad, (bad,good) => bad+good, (bad,good) => good+bad];
  for (const order of orders) {
    const bytes = await fixture(async zip => zip.file('_rels/.rels',(await zip.file('_rels/.rels').async('string')).replace(valid,good=>order(good.replace('word/document.xml','../escape.xml').replace(/Id="[^"]*"/,'Id="bad"'),good))));
    await assert.rejects(new DocxRaySDK().inspect(bytes),/main document relationship target is invalid/);
    const cli = pythonRunner.spawnPythonSync(['-c','import sys; from xray_docx.service import inspect_docx; inspect_docx(sys.stdin.buffer.read())'],{input:bytes});
    assert.match(cli.stderr.toString(),/DocxError: The main document relationship target is invalid/);
  }
});
