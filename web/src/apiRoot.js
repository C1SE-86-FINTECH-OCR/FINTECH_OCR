// Public mobile builds must never call localhost on the phone or a foreign API.
export function resolveApiRoot(configured, location = globalThis.location) {
  const value=String(configured||'').trim().replace(/\/$/,'');
  const local=['localhost','127.0.0.1','[::1]','::1'].includes(location?.hostname);
  if(!local)return '/api/v1';
  if(!value)return '/api/v1';
  if(value.startsWith('/')&&!value.startsWith('//'))return value;
  try{
    const url=new URL(value);
    if(['http:','https:'].includes(url.protocol)&&!url.username&&!url.password)return value;
  }catch{}
  return '/api/v1';
}
