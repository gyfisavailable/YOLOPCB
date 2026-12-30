"""Official KiCad CLI jobs on saved project files; never overwrite a live document."""
import hashlib
import json
import subprocess
import time
import uuid
from pathlib import Path

CLI_LABELS={'run_erc':'原理图 ERC 检查','run_drc':'PCB DRC 检查','export_artifacts':'导出设计文件'}
EXPORTS={
    'schematic_pdf': ('sch', 'pdf', 'schematic.pdf', []),
    'bom': ('sch', 'bom', 'bom.csv', []),
    'netlist': ('sch', 'netlist', 'netlist.net', []),
    'gerbers': ('pcb', 'gerbers', 'gerbers/', []),
    'drill': ('pcb', 'drill', 'drill/', []),
    'positions': ('pcb', 'pos', 'positions.csv', ['--format','csv','--units','mm']),
    'pcb_svg': ('pcb', 'svg', 'board.svg', ['--layers','F.Cu,B.Cu,Edge.Cuts']),
    'step': ('pcb', 'step', 'board.step', []),
}


class KiCadCli:
    def __init__(self, runtime, project, env=None):
        self.executable=Path(runtime)/'bin/kicad-cli.exe'
        self.board=Path(project['board']).resolve()
        self.schematic=self.board.with_suffix('.kicad_sch')
        self.env=env

    def run(self, name, args, cancelled, *, extra_options=(), refill_zones=True):
        if name not in CLI_LABELS:raise ValueError('未知 KiCad CLI 操作。')
        if cancelled.is_set():raise RuntimeError('任务已停止。')
        if name=='export_artifacts':
            kind=args.get('kind')
            if kind not in EXPORTS:raise ValueError('不支持的导出格式。')
            document,command,filename,options=EXPORTS[kind]
            prefix=[document,'export',command]
        else:
            document='sch' if name=='run_erc' else 'pcb'
            command='erc' if name=='run_erc' else 'drc'
            filename=command+'.json';options=['--format','json','--exit-code-violations']
            if name=='run_drc' and refill_zones:options.append('--refill-zones')
            prefix=[document,command]
        source=self.schematic if document=='sch' else self.board
        if not source.is_file():raise RuntimeError('请先在 KiCad 中创建并保存 '+source.name)
        before=hashlib.sha256(source.read_bytes()).hexdigest()
        directory=self.board.parent/'artifacts'/(time.strftime('%Y%m%d-%H%M%S')+'-'+uuid.uuid4().hex[:8])
        directory.mkdir(parents=True)
        output=directory/filename
        if filename.endswith('/'):output.mkdir(parents=True)
        argv=[str(self.executable),*prefix,*options,*extra_options,'--output',str(output),str(source)]
        process=subprocess.Popen(argv,cwd=source.parent,env=self.env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                                 text=True,encoding='utf-8',errors='replace',creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        deadline=time.monotonic()+180
        try:
            while True:
                if cancelled.is_set():raise RuntimeError('CLI 任务已停止；未完成的输出不会作为有效结果。')
                if time.monotonic()>deadline:raise RuntimeError('KiCad CLI 超时，请检查工程和输出日志。')
                try:
                    stdout,stderr=process.communicate(timeout=.2);break
                except subprocess.TimeoutExpired:pass
        finally:
            if process.poll() is None:
                process.kill();process.communicate()
        (directory/'command.log').write_text(stdout+'\n'+stderr,encoding='utf-8')
        # KiCad uses code 5 for completed checks with design violations, not an execution failure.
        if process.returncode not in ((0,5) if name in ('run_erc','run_drc') else (0,)):
            raise RuntimeError(f'KiCad CLI 返回 {process.returncode}：{(stderr or stdout)[-2000:]}。日志：{directory / "command.log"}')
        files=[str(p) for p in directory.rglob('*') if p.is_file() and p.name!='command.log']
        if not files:raise RuntimeError(f'KiCad CLI 未生成输出；请检查 {directory / "command.log"}')
        after=hashlib.sha256(source.read_bytes()).hexdigest()
        result={'source':'saved_files','sourceFile':str(source),'sourceHash':before,
                'sourceChangedDuringRun':before!=after,'artifactDirectory':str(directory),'files':files,
                'exitCode':process.returncode,'notice':'基于已保存文件；不包含原生编辑器中尚未保存的修改。'}
        if name in ('run_erc','run_drc'):
            report=json.loads(output.read_text(encoding='utf-8'))
            if name=='run_drc':
                gaps=report.get('unconnected_items', [])
                result.update(unconnectedCount=len(gaps),
                              unconnectedItems=[entry['items'] for entry in gaps[:50]],
                              unconnectedTruncated=len(gaps)>50,
                              drcErrors=sum(v.get('severity')=='error' for v in report.get('violations', [])))
            violations=[]
            def collect(value):
                if isinstance(value,dict):
                    if 'severity' in value and 'description' in value:violations.append(value)
                    else:
                        for child in value.values():collect(child)
                elif isinstance(value,list):
                    for child in value:collect(child)
            collect(report)
            result.update(passed=process.returncode==0 and before==after,
                          violationCount=len(violations),violations=violations[:50],truncated=len(violations)>50)
        return result
