// Stock CLI against an INSTALLER-GENERATED receipt and the INSTALLED BINS runtime (managed Node).
// Required inputs come from env and are never hard-coded; missing inputs FAIL the run.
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
const RECEIPT=process.env.XIIO_BINS_RECEIPT, NODE=process.env.XIIO_MANAGED_NODE, RUNTIME=process.env.XIIO_BINS_INSTALLED_RUNTIME;
if(!RECEIPT||!NODE||!RUNTIME)throw new Error('QUALIFICATION_FAIL: XIIO_BINS_RECEIPT, XIIO_MANAGED_NODE and XIIO_BINS_INSTALLED_RUNTIME must be set; missing inputs fail, never skip');
const PORT=Number(process.env.XIIO_TEST_PORT||18797);
let svc, tmp=fs.mkdtempSync(path.join(os.tmpdir(),'xiio-installed-'));
test.before(async()=>{
  const env={PATH:'/usr/bin:/bin',BINS_SEARCH_HOST:'127.0.0.1',BINS_SEARCH_PORT:String(PORT),BINS_SEARCH_DATA_DIR:path.join(tmp,'search'),BINS_LOCAL_FILE_DATA_DIR:path.join(tmp,'files'),BINS_LOCAL_FILE_ROOTS:path.join(tmp,'files')};
  fs.mkdirSync(env.BINS_SEARCH_DATA_DIR,{recursive:true});fs.mkdirSync(env.BINS_LOCAL_FILE_DATA_DIR,{recursive:true});
  svc=spawn(NODE,[path.join(RUNTIME,'server/bins-search-runtime.mjs')],{env,stdio:'ignore'});
  for(let i=0;i<50;i++){try{const r=await fetch(`http://127.0.0.1:${PORT}/health`);if(r.ok)return;}catch{}await new Promise(r=>setTimeout(r,200));}
  throw new Error('INSTALLED_RUNTIME_DID_NOT_START');
});
test.after(()=>{if(svc)svc.kill();fs.rmSync(tmp,{recursive:true,force:true});});
const baseEnv=(receiptPath)=>({...process.env,XIIO_INSTALLER_RECEIPT:receiptPath,XIIO_PRODUCT_ADAPTER_BASE:`http://127.0.0.1:${PORT}`});
async function call(tool,env){
  try{const r=await run(process.execPath,[cli,'product-call','xi-io-bins',tool],{env,encoding:'utf8'});return {code:0,out:JSON.parse(r.stdout)};}
  catch(e){return {code:e.code,out:JSON.parse(e.stdout||'{}')};}
}
test('HEALTH via stock CLI from Installer receipt reaches installed runtime',async()=>{
  const r=await call('health',baseEnv(RECEIPT));
  assert.equal(r.code,0);assert.equal(r.out.state,'DISPATCHED');assert.equal(r.out.status,200);assert.match(r.out.body,/READY/);
});
test('WRITE without Ward refused before dispatch',async()=>{
  const r=await call('create_local_file',baseEnv(RECEIPT));
  assert.equal(r.code,3);assert.equal(r.out.reason,'WARD_ALLOW_REQUIRED');
});
test('CONTROL: tampered installed contract bytes refused before dispatch',async()=>{
  const rec=JSON.parse(fs.readFileSync(RECEIPT,'utf8'));
  const bad=path.join(tmp,'tampered-contract.json');
  fs.writeFileSync(bad,fs.readFileSync(rec.fields.product_tool_contract,'utf8')+'\n');
  rec.fields.product_tool_contract=bad;
  const rp=path.join(tmp,'receipt-tampered.json');fs.writeFileSync(rp,JSON.stringify(rec));
  const r=await call('health',baseEnv(rp));
  assert.equal(r.code,3);assert.equal(r.out.reason,'TOOL_CONTRACT_SHA_MISMATCH');
});
