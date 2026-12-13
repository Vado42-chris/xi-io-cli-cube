// Stock CLI, Installer VERIFIER (not a supplied file), pinned owner+generation from a deployment profile,
// against the installed BINS runtime. Required inputs come from env; a missing input FAILS the run.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {execFile,spawn} from 'node:child_process';
import {promisify} from 'node:util';
import {fileURLToPath} from 'node:url';
const run=promisify(execFile);
const cli=fileURLToPath(new URL('../native/hex/cli-source/src/xiio.mjs',import.meta.url));
const need=k=>{if(!process.env[k])throw new Error('QUALIFICATION_FAIL: '+k+' must be set; missing inputs fail, never skip');return process.env[k];};
const RECEIPT=need('XIIO_BINS_RECEIPT'),NODE=need('XIIO_MANAGED_NODE'),RUNTIME=need('XIIO_BINS_INSTALLED_RUNTIME'),INSTALLER=need('XIIO_INSTALLER_SRC'),GEN=need('XIIO_BINS_GENERATION');
const OWNER=process.env.XIIO_BINS_OWNER||'Vado42-chris/xi-io_bins';
const PORT=Number(process.env.XIIO_TEST_PORT||18797);
let svc,tmp=fs.mkdtempSync(path.join(os.tmpdir(),'xiio-installed-'));
const profile=(gen)=>{const p=path.join(tmp,'profile-'+gen.slice(0,8)+'.json');fs.writeFileSync(p,JSON.stringify({dependencies:{'bins-runtime':{owner_repo:OWNER,accepted_generation:gen}}}));return p;};
test.before(async()=>{
  const env={PATH:'/usr/bin:/bin',BINS_SEARCH_HOST:'127.0.0.1',BINS_SEARCH_PORT:String(PORT),BINS_SEARCH_DATA_DIR:path.join(tmp,'search'),BINS_LOCAL_FILE_DATA_DIR:path.join(tmp,'files'),BINS_LOCAL_FILE_ROOTS:path.join(tmp,'files')};
  fs.mkdirSync(env.BINS_SEARCH_DATA_DIR,{recursive:true});fs.mkdirSync(env.BINS_LOCAL_FILE_DATA_DIR,{recursive:true});
  svc=spawn(NODE,[path.join(RUNTIME,'server/bins-search-runtime.mjs')],{env,stdio:'ignore'});
  for(let i=0;i<50;i++){try{const r=await fetch(`http://127.0.0.1:${PORT}/health`);if(r.ok)return;}catch{}await new Promise(r=>setTimeout(r,200));}
  throw new Error('INSTALLED_RUNTIME_DID_NOT_START');
});
test.after(()=>{if(svc)svc.kill();fs.rmSync(tmp,{recursive:true,force:true});});
const env=(receipt,gen=GEN)=>({...process.env,XIIO_INSTALLER_RECEIPT:receipt,XIIO_INSTALLER_SRC:INSTALLER,XIIO_DEPLOYMENT_PROFILE:profile(gen),XIIO_PRODUCT_ADAPTER_BASE:`http://127.0.0.1:${PORT}`});
async function call(tool,e){
  try{const r=await run(process.execPath,[cli,'product-call','xi-io-bins',tool],{env:e,encoding:'utf8'});return {code:0,out:JSON.parse(r.stdout)};}
  catch(err){return {code:err.code,out:JSON.parse(err.stdout||'{}')};}
}
test('HEALTH: stock CLI, Installer verifier, pinned profile, installed runtime → 200 READY',async()=>{
  const r=await call('health',env(RECEIPT));
  assert.equal(r.code,0);assert.equal(r.out.state,'DISPATCHED');assert.equal(r.out.status,200);assert.match(r.out.body,/READY/);
});
test('WRITE without Ward refused before dispatch',async()=>{
  const r=await call('create_local_file',env(RECEIPT));
  assert.equal(r.code,3);assert.equal(r.out.reason,'WARD_ALLOW_REQUIRED');
});
test('CONTROL: wrong pinned generation is refused by the Installer verifier',async()=>{
  const r=await call('health',env(RECEIPT,'0'.repeat(40)));
  assert.equal(r.code,3);assert.equal(r.out.reason,'VERIFIER_REFUSED');
});
test('CONTROL: caller-supplied file that says VERIFIED is not trusted',async()=>{
  const fake=path.join(tmp,'fake-verified.json');
  fs.writeFileSync(fake,JSON.stringify({schema:'xiio.installer-dependency-binding-receipt/v1',state:'VERIFIED',custody_verified:true,dependency_id:'bins-runtime',owner_repo:OWNER,accepted_generation:GEN,runtime_exports:{},fields:{}}));
  const r=await call('health',env(fake));
  assert.equal(r.code,3);assert.equal(r.out.reason,'VERIFIER_REFUSED');
});
