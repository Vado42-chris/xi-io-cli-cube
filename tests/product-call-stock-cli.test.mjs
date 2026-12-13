// DRAFT (local, uncommitted). Runs the STOCK CLI as a child process against a REAL BINS search runtime on loopback.
// BINS checkout comes from XIIO_BINS_CHECKOUT (no path is hard-coded here). Missing checkout FAILS the run; it never skips.
// Ward is still a file input; BINS still refuses its own admission. This proves dispatch and fail-closed behavior only.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
import {fileURLToPath,pathToFileURL} from 'node:url';
import {descriptorDigest} from '../native/hex/cli-source/src/product-tools.mjs';
const run=promisify(execFile);
const cli=fileURLToPath(new URL('../native/hex/cli-source/src/xiio.mjs',import.meta.url));
const BINS=process.env.XIIO_BINS_CHECKOUT;
const descriptor={product:'xi-io-bins',owner:'bins-owner',generation:'g2',tools:[
  {name:'health',protected:false,method:'GET',path:'/health'},
  {name:'create_local_file',protected:true,method:'POST',path:'/api/resources/local-files'}]};
let rt,tmp,requests=0;
if(!BINS)throw new Error('QUALIFICATION_FAIL: XIIO_BINS_CHECKOUT is not set; a missing BINS checkout must fail, not skip');
test.before(async()=>{
  tmp=fs.mkdtempSync(path.join(os.tmpdir(),'xiio-bins-loopback-'));
  const m=await import(pathToFileURL(path.join(BINS,'server/bins-search-runtime.mjs')).href);
  rt=await m.startBinsSearchRuntime({host:'127.0.0.1',port:0,rootDir:path.join(tmp,'search'),fileRootDir:path.join(tmp,'files'),allowedFileRoots:[tmp]});
  rt.server.on('request',()=>{requests++;});
});
test.after(async()=>{
  if(rt)await new Promise(r=>rt.server.close(r));
  if(tmp)fs.rmSync(tmp,{recursive:true,force:true});
});
function setup({digest=descriptorDigest(descriptor),verified=true,ward}={}){
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'xiio-cli-'));
  const env={...process.env,XIIO_PRODUCT_DESCRIPTORS:path.join(dir,'d.json'),XIIO_INSTALLER_BINDINGS:path.join(dir,'b.json'),XIIO_PRODUCT_ADAPTER_BASE:`http://127.0.0.1:${rt.port}`};
  fs.writeFileSync(env.XIIO_PRODUCT_DESCRIPTORS,JSON.stringify([descriptor]));
  fs.writeFileSync(env.XIIO_INSTALLER_BINDINGS,JSON.stringify([{product:'xi-io-bins',owner:'bins-owner',descriptor_digest:digest,verified,binding_ref:'inst-1'}]));
  if(ward){env.XIIO_WARD_DECISION=path.join(dir,'w.json');fs.writeFileSync(env.XIIO_WARD_DECISION,JSON.stringify(ward));}
  return {dir,env};
}
async function call(tool,env){
  try{const r=await run(process.execPath,[cli,'product-call','xi-io-bins',tool],{env,encoding:'utf8'});return {code:0,out:JSON.parse(r.stdout)};}
  catch(e){return {code:e.code,out:JSON.parse(e.stdout||'{}')};}
}
const WARD_OK={decision:'ALLOW',tool:'create_local_file',product:'xi-io-bins',decision_ref:'ward:test-1'};
test('DISPATCH: unprotected health call reaches real BINS once',async()=>{
  const before=requests;const {env}=setup();
  const r=await call('health',env);
  assert.equal(r.code,0);assert.equal(r.out.state,'DISPATCHED');assert.equal(r.out.status,200);
  assert.match(r.out.body,/READY/);assert.equal(requests-before,1);
});
test('FAIL-CLOSED: protected write without Ward never reaches BINS',async()=>{
  const before=requests;const {env}=setup();
  const r=await call('create_local_file',env);
  assert.equal(r.code,3);assert.equal(r.out.reason,'WARD_ALLOW_REQUIRED');assert.equal(requests-before,0);
});
test('FAIL-CLOSED: protected write with ALLOW reaches BINS, which refuses admission itself',async()=>{
  const before=requests;const {env}=setup({ward:WARD_OK});
  const r=await call('create_local_file',env);
  assert.equal(r.code,5);assert.equal(r.out.state,'DISPATCH_FAILED');assert.equal(r.out.status,503);
  assert.match(r.out.body,/BINS_LOCAL_FILE_ADMISSION_ADAPTER_UNBOUND/);assert.equal(requests-before,1);
});
test('FAIL-CLOSED: wrong-generation binding never reaches BINS',async()=>{
  const before=requests;const {env}=setup({digest:descriptorDigest({...descriptor,generation:'g1'})});
  const r=await call('health',env);
  assert.equal(r.code,3);assert.equal(r.out.reason,'NO_VERIFIED_INSTALLER_BINDING');assert.equal(requests-before,0);
});
test('FAIL-CLOSED: non-loopback adapter base is refused before any request',async()=>{
  const before=requests;const {env}=setup();
  env.XIIO_PRODUCT_ADAPTER_BASE='http://10.0.0.5:8796';
  const r=await call('health',env);
  assert.equal(r.code,3);assert.equal(r.out.reason,'ADAPTER_NOT_LOOPBACK');assert.equal(requests-before,0);
});
test('FAIL-CLOSED: no adapter bound stops at dispatch (control)',async()=>{
  const {env}=setup();delete env.XIIO_PRODUCT_ADAPTER_BASE;
  const r=await call('health',env);
  assert.equal(r.code,4);assert.equal(r.out.reason,'ADAPTER_NOT_BOUND');
});
