import {spawn} from 'node:child_process';
import {existsSync} from 'node:fs';
import {fileURLToPath} from 'node:url';
import path from 'node:path';
const backend=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'..');
const python=path.join(backend,'.venv',process.platform==='win32'?'Scripts/python.exe':'bin/python');
if(!existsSync(python)){console.error('Không tìm thấy backend/.venv. Hãy chuẩn bị môi trường Backend hiện có.');process.exit(1)}
const mode=process.argv.includes('--frontend')||process.argv.includes('--build');
const child=spawn(python,[path.join(backend,mode?'tools/runtime_launch.py':'tools/mobile_access.py'),...process.argv.slice(2)],{cwd:backend,stdio:'inherit',env:{...process.env,PYTHONUTF8:'1',PYTHONIOENCODING:'utf-8'}});
process.on('SIGINT',()=>{}); // Python handles Ctrl+C and shuts down only its owned children.
child.on('error',()=>{console.error('Không khởi động được Mobile Web Access.');process.exitCode=1});
child.on('exit',code=>{process.exitCode=code??1});
