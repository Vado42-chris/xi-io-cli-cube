from __future__ import annotations
from typing import Any
class RunningGenerationError(RuntimeError): pass
def _text(value:Any,code:str)->str:
 out=str(value or "").strip()
 if not out: raise RunningGenerationError(code)
 return out
def verify_running_generation(*,declared_generation:str,health:dict[str,Any],generation_field:str="generation",expected_health_schema:str|None=None,expected_health_identity:dict[str,str]|None=None)->dict[str,Any]:
 declared=_text(declared_generation,"RUNNING_GENERATION_DECLARED_REQUIRED")
 if not isinstance(health,dict): raise RunningGenerationError("RUNNING_GENERATION_HEALTH_OBJECT_REQUIRED")
 running=_text(health.get(generation_field),"RUNNING_GENERATION_READBACK_REQUIRED")
 if running!=declared: raise RunningGenerationError("RUNNING_GENERATION_MISMATCH")
 observed_schema=None
 if expected_health_schema is not None:
  expected_schema=expected_health_schema
  if not isinstance(expected_schema,str) or not expected_schema or expected_schema!=expected_schema.strip():
   raise RunningGenerationError("RUNNING_HEALTH_SCHEMA_EXPECTED_INVALID")
  observed_schema=health.get("schema")
  if not isinstance(observed_schema,str) or not observed_schema:
   raise RunningGenerationError("RUNNING_HEALTH_SCHEMA_READBACK_REQUIRED")
  if observed_schema!=expected_schema: raise RunningGenerationError("RUNNING_HEALTH_SCHEMA_MISMATCH")
 observed_identity={}
 if expected_health_identity is not None:
  if not isinstance(expected_health_identity,dict): raise RunningGenerationError("RUNNING_HEALTH_IDENTITY_EXPECTED_INVALID")
  for key,value in sorted(expected_health_identity.items()):
   if not isinstance(key,str) or not key or not isinstance(value,str) or not value:
    raise RunningGenerationError("RUNNING_HEALTH_IDENTITY_EXPECTED_INVALID")
   observed=health.get(key)
   if not isinstance(observed,str): raise RunningGenerationError("RUNNING_HEALTH_IDENTITY_READBACK_REQUIRED:"+key)
   if observed!=value: raise RunningGenerationError("RUNNING_HEALTH_IDENTITY_MISMATCH:"+key)
   observed_identity[key]=observed
 out={"schema":"xiio.installer-running-generation-readback/v1","state":"CURRENT","declared_generation":declared,"running_generation":running,"generation_field":generation_field,"provider_effect":False,"effect_authority":False}
 if observed_schema is not None: out["health_schema"]=observed_schema
 if observed_identity: out["health_identity"]=observed_identity
 return out
