"""Summarize completed replay files; never equate a sampled non-hit with physical failure."""
import csv
import json
from pathlib import Path
import sys


def report(folder):
    gui=json.loads((folder/'gui.json').read_text(encoding='utf8'))
    lines=['# 字形录像：本格到位与下一电极光学接触','',
           '仅位置核对，未切换电极。中间拍：同一连通主体覆盖本格、接触指定下一电极，连续 5 个不同 SDK 帧后记为可接续。'
           '终点或计划等待不检查下一电极。覆盖率分母为整正后的目标格投影面积，不是齿形铜面面积。'
           '标为“光学接触”的边界由同装夹可见空铜面估计，不等于经独立 Gerber 配准或牵引实验证实。','']
    for name in ('ZJU','CSE'):
        d=json.loads((folder/(name+'.json')).read_text(encoding='utf8'))
        with (folder/(name+'_frames.csv')).open(encoding='utf-8-sig',newline='') as f:rows=list(csv.DictReader(f))
        terminal=d['phases'][-1]
        term=[r for r in rows if int(r['phase'])==terminal['phase']]
        last=max(int(r['sdk']) for r in term)
        final=[r for r in term if int(r['sdk'])==last and r['arrived']=='True']
        moves={}
        for r in rows:
            if r['c']:
                moves.setdefault((int(r['phase']),r['task'],int(r['b']),int(r['c'])),[]).append(r)
        hits={k:next(r for r in v if r['step_ready']=='True') for k,v in moves.items() if any(
            r['step_ready']=='True' for r in v)}
        g=gui[name]
        lines.extend([f'## {name}','',f"视频：{d['case']['video']}",'',
            f"检查 {len(d['phases'])} 个回执拍的 {sum(p['samples'] for p in d['phases'])} 个不同源帧。"
            '中间拍取回执后至下一操作前的首末各至多 6 帧，终拍取最后 24 帧；未将剪辑重复帧、跳号或人工操作跨段拼成确认窗口。','',
            f"终拍 {terminal['phase']}，最后 SDK 帧 {last}：{len(final)}/{terminal['targets']} 个目标到位。"
            f"终拍同时全部确认 {terminal['all_confirmed_frames']}/{terminal['samples']} 帧。",
            f"按原采集节奏送入上位机：{g['accepted']}/{g['input']} 帧送达检测结果，最多同时主体到位 {g['max_body_arrived']} 格，"
            f"P95 返回耗时 {g['p95_return_ms']} ms；不包含真实 USB 采集和现场录像竞争。",'',
            f'有后继且取到样本的 {len(moves)} 个“拍＋任务”中，{len(hits)} 个在抽查窗口内同时满足覆盖、光学接触和连续性。'
            '这是抽查见证数，不是运输成功率；未确认不代表整个保持期间未接触。',''])
        if name=='ZJU':
            lines+=['| 补样目标 | 最后 24 帧覆盖目标面积 | 确认帧数 | 首次确认 SDK 帧（所取末段内） |',
                    '|---|---:|---:|---:|']
            for i in (192,232,237):
                v=terminal['focus'][str(i)]
                events=[int(r['sdk']) for r in term if r['b']==str(i) and r['arrived']=='True']
                lines.append(f"| {i} | {100*v['rho'][0]:.1f}% 至 {100*v['rho'][1]:.1f}% | {v['confirmed']}/24 | {min(events) if events else '无'} |")
            lines+=['']
        if hits:
            lines+=['| 拍 | 计划任务 | 本格 → 下一格 | 首次可接续 SDK 帧（抽查内） | 紧接下一拍抽查见目标主体到位 |',
                    '|---:|---|---|---:|---|']
            for (p,n,b,c),r in sorted(hits.items()):
                found=any(int(v['phase'])==p+1 and v['task']==n and v['b']==str(c) and v['arrived']=='True' for v in rows)
                lines.append(f"| {p} | {n} | {b} → {c} | {r['sdk']} | {'观察到' if found else '未确认'} |")
            lines+=['']
    lines+=['以上按计划目标位置关联，不等于已证明补样前后身份相同。开环历史回执只用于界定拍号，不作为视觉标签。'
            '跨格占据没有释放；终拍不要求没有非目标液滴。无人工逐帧真值或独立齿缘误差标定，不能据此计算接触准确率，也不授权自动输出。']
    (folder/'回放验收.md').write_text('\n'.join(lines)+'\n',encoding='utf8')


if __name__=='__main__':report(Path(sys.argv[1]))
