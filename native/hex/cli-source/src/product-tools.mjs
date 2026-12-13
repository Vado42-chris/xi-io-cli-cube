// DRAFT (local, uncommitted). Proposal per owner direction:
// - Contract source: the product owner's descriptor (NOT the health catalog).
// - Installed proof: a verified Installer binding that names the same descriptor digest.
// - CLI reads both; a tool is listed only when both agree.
// - Ward decides every protected call. The CLI never grants authority.
// Host, route and storage are supplied by the deployment profile, never by this module.
import {createHash} from 'node:crypto';
import fs from 'node:fs';

export function descriptorDigest(descriptor){
  return 'sha256:'+createHash('sha256').update(JSON.stringify(descriptor)).digest('hex');
}

// Validates an owner descriptor. Returns {ok, reason}.
export function validateDescriptor(d){
  if(!d||typeof d!=='object')return {ok:false,reason:'DESCRIPTOR_MISSING'};
  if(typeof d.product!=='string'||!d.product)return {ok:false,reason:'PRODUCT_MISSING'};
  if(typeof d.owner!=='string'||!d.owner)return {ok:false,reason:'OWNER_MISSING'};
  if(!Array.isArray(d.tools))return {ok:false,reason:'TOOLS_MISSING'};
  for(const t of d.tools){
    if(!t||typeof t.name!=='string'||!t.name)return {ok:false,reason:'TOOL_NAME_MISSING'};
    if(typeof t.protected!=='boolean')return {ok:false,reason:'TOOL_PROTECTION_UNDECLARED:'+t.name};
  }
  return {ok:true,reason:null};
}

// Lists a tool only when the descriptor is valid AND a verified Installer binding
// names the same product, owner and descriptor digest.
export function discoverTools({descriptors=[],installerBindings=[]}){
  const out=[];
  for(const d of descriptors){
    const v=validateDescriptor(d);
    if(!v.ok){out.push({product:d?.product||null,listed:false,reason:v.reason});continue;}
    const digest=descriptorDigest(d);
    const b=installerBindings.find(x=>x.product===d.product&&x.owner===d.owner&&x.descriptor_digest===digest&&x.verified===true);
    if(!b){out.push({product:d.product,listed:false,reason:'NO_VERIFIED_INSTALLER_BINDING'});continue;}
    out.push({product:d.product,listed:true,tools:d.tools.map(t=>({name:t.name,protected:t.protected,method:t.method,path:t.path})),binding_ref:b.binding_ref});
  }
  return out;
}

// The CLI only plans a call. Protected calls need an ALLOW decision from Ward for this exact call.
export function planProductCall({discovery,product,tool,wardDecision}){
  const p=discovery.find(x=>x.product===product&&x.listed);
  if(!p){const u=discovery.find(x=>x.product===product);return {state:'REFUSED',reason:u?.reason||'TOOL_NOT_DISCOVERED'};}
  const t=p.tools.find(x=>x.name===tool);
  if(!t)return {state:'REFUSED',reason:'TOOL_NOT_IN_DESCRIPTOR'};
  if(!t.method||!t.path)return {state:'REFUSED',reason:'TOOL_ROUTE_UNDECLARED'};
  if(!t.protected)return {state:'READY',reason:null,authority:'none_required',route:{method:t.method,path:t.path}};
  if(!wardDecision||wardDecision.decision!=='ALLOW'||wardDecision.tool!==tool||wardDecision.product!==product)
    return {state:'REFUSED',reason:'WARD_ALLOW_REQUIRED'};
  return {state:'READY',reason:null,authority:'ward_allow',decision_ref:wardDecision.decision_ref,route:{method:t.method,path:t.path}};
}

// Reads an Installer dependency-binding receipt (verified output) and derives the descriptor
// from the installed tool-contract bytes. The contract's SHA-256 must equal the receipt's export.
export function receiptToDescriptorAndBinding(receipt){
  if(receipt?.schema!=='xiio.installer-dependency-binding-receipt/v1')return {refused:'RECEIPT_SCHEMA_INVALID'};
  if(receipt.state!=='VERIFIED'||receipt.custody_verified!==true)return {refused:'RECEIPT_NOT_VERIFIED'};
  const exp=receipt.runtime_exports?.product_tool_contract, file=receipt.fields?.product_tool_contract;
  if(!exp||!file)return {refused:'TOOL_CONTRACT_EXPORT_MISSING'};
  const bytes=fs.readFileSync(file);
  if(createHash('sha256').update(bytes).digest('hex')!==exp.sha256)return {refused:'TOOL_CONTRACT_SHA_MISMATCH'};
  const contract=JSON.parse(bytes.toString('utf8'));
  if(!contract.product||!contract.owner)return {refused:'TOOL_CONTRACT_IDENTITY_MISSING'};
  if(contract.owner!==receipt.owner_repo)return {refused:'TOOL_CONTRACT_OWNER_MISMATCH'};
  const descriptor={product:contract.product,owner:contract.owner,tools:contract.tools};
  const binding={product:contract.product,owner:receipt.owner_repo,descriptor_digest:descriptorDigest(descriptor),verified:true,binding_ref:receipt.binding_receipt_path||receipt.binding_sha256};
  return {descriptor,binding};
}
