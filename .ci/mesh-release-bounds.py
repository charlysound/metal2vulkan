"""Measure authored mesh pipelines through the identified optimized translator.

Run the batch in a MemoryMax=500M, MemorySwapMax=0 user service. Each attempt
has its own process group and scratch directory and a 20 second wall deadline.
Only authored inputs are used; this program opens no Vulkan device.
"""
import datetime
import hashlib
import json
import os
from pathlib import Path
import resource
import signal
import subprocess
import tempfile
import time

ROOT = Path('/work')
RUNTIME = Path('/work')
TOOLS = Path('/usr')
WORKER = Path('/work/target/release/examples/mesh-budget-verify')
PUBLIC = RUNTIME/'crates/metal2vulkan-validation/fixtures/public'
PROFILES = RUNTIME/'crates/metal2vulkan-validation/profiles'
CASES = [
    ('examples/icb_linked_arguments.ll', 'plain_object', 'payload_mesh'),
    ('examples/icb_linked_arguments.ll', 'texture_object', 'payload_mesh'),
    ('examples/icb_linked_arguments.ll', '-', 'varying_mesh'),
    ('examples/icb_linked_arguments.ll', '-', 'depth_mesh'),
    ('examples/icb_linked_arguments.ll', '-', 'position_mesh'),
    ('examples/icb_direct_arguments.ll', 'plain_object', 'plain_mesh'),
    ('examples/icb_direct_arguments.ll', 'texture_object', 'texture_mesh'),
    ('engine/mesh_partial_barrier.ll', 'mesh_partial_barrier_uniform', 'mesh_partial_barrier_mesh'),
    ('engine/mesh_partial_barrier.ll', 'mesh_partial_barrier_early_return', 'mesh_partial_barrier_mesh'),
    ('engine/mesh_partial_barrier.ll', 'mesh_partial_barrier_if', 'mesh_partial_barrier_mesh'),
    ('engine/mesh_outputs.ll', 'mesh_outputs_object', 'mesh_outputs_triangles'),
    ('engine/mesh_order.ll', 'mesh_order_object', 'mesh_order_mesh'),
    ('engine/mesh_barrier.ll', 'mesh_barrier_object', 'mesh_barrier_mesh'),
    ('engine/mesh_draws.ll', 'mesh_draws_object', 'mesh_draws_mesh'),
    ('reflection/mesh_functions.ll', 'reflection_object', 'reflection_mesh'),
]
NAMES = ['amd-780m-radv', 'nvidia-rtx50-linux', 'gate-lavapipe']


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def limits():
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_AS, (500*1024**2, 500*1024**2))


def main():
    cgroup = Path('/sys/fs/cgroup')/next(
        line.split(':', 2)[2].strip().lstrip('/')
        for line in Path('/proc/self/cgroup').read_text().splitlines() if line.startswith('0:'))
    assert (cgroup/'memory.max').read_text().strip() == str(500*1024**2)
    assert (cgroup/'memory.swap.max').read_text().strip() == '0'
    report = {
        'created_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
        'runtime_head': subprocess.check_output(['git', '-C', RUNTIME, 'rev-parse', 'HEAD'], text=True).strip(),
        'worker_sha256': sha(WORKER), 'worker_source_sha256': sha(ROOT/'.ci/mesh-budget-worker.rs'),
        'dependency_commit': '14536cadaaead67ad52527e86ede3fd98b9f3127', 'assembler': str(Path('/usr/bin/llvm-as')),
        'scope': f'{len(CASES)*len(NAMES)} authored object/mesh pipelines, {len(CASES)} cases on 3 queried device profiles, including the 79,257-byte authored icb_linked_arguments input; translation plus SPIR-V validation and reporting; no GPU device',
        'memory_limit_bytes': 500*1024**2, 'deadline_seconds': 20, 'rows': [],
    }
    env = dict(os.environ, METAL2VULKAN_SPIRV_VAL=str(Path('/usr/bin/spirv-val')))
    with tempfile.TemporaryDirectory(prefix='reims-mesh-release-') as scratch:
        scratch = Path(scratch)
        assembled = {}
        for relative, _, _ in CASES:
            if relative in assembled:
                continue
            target = scratch/(Path(relative).stem+'.air')
            with (PUBLIC/relative).open('rb') as source, target.open('wb') as output:
                subprocess.run([Path('/usr/bin/llvm-as'), '-o', '-', '-'],
                               stdin=source, stdout=output, check=True, timeout=20)
            assembled[relative] = target
        for relative, object_entry, mesh_entry in CASES:
            for name in NAMES:
                with tempfile.TemporaryDirectory(prefix='attempt-', dir=scratch) as attempt:
                    metrics = Path(attempt)/'time.txt'
                    command = ['/usr/bin/time', '-v', '-o', str(metrics), str(WORKER),
                               str(assembled[relative]), str(PROFILES/(name+'.json')),
                               object_entry, mesh_entry, attempt]
                    began = time.monotonic()
                    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                               text=True, env=env, start_new_session=True, preexec_fn=limits)
                    try:
                        stdout, stderr = process.communicate(timeout=20)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.communicate()
                        raise RuntimeError(f'20 second translation deadline: {relative} {name}')
                    elapsed = time.monotonic()-began
                    text = metrics.read_text()
                    peak_kib = int(next(line.split(':', 1)[1] for line in text.splitlines()
                                        if 'Maximum resident set size' in line))
                    row = {'fixture': relative, 'source_bytes': (PUBLIC/relative).stat().st_size,
                           'air_bytes': assembled[relative].stat().st_size, 'air_sha256': sha(assembled[relative]),
                           'object': object_entry, 'mesh': mesh_entry, 'profile': name,
                           'profile_sha256': sha(PROFILES/(name+'.json')), 'wall_seconds': elapsed,
                           'max_process_rss_kib': peak_kib, 'exit': process.returncode}
                    if process.returncode:
                        row['error'] = stderr
                    else:
                        row['result'] = json.loads(stdout)
                    report['rows'].append(row)
                    print(json.dumps(row), flush=True)
                    if process.returncode:
                        raise RuntimeError(stderr)
        report['batch_cgroup_peak_bytes'] = int((cgroup/'memory.peak').read_text())
        report['batch_memory_events'] = (cgroup/'memory.events').read_text()
        assert report['batch_cgroup_peak_bytes'] <= report['memory_limit_bytes']
        report['slowest_wall_seconds'] = max(row['wall_seconds'] for row in report['rows'])
        report['all_passed'] = len(report['rows']) == len(CASES)*len(NAMES) and all(row['exit'] == 0 for row in report['rows'])
        (ROOT/'release-bounds.json').write_text(json.dumps(report, indent=2)+'\n')
        print(f'PASS: {len(report["rows"])} optimized mesh translations, each below 20 seconds; complete batch below 500 MiB', flush=True)


if __name__ == '__main__':
    main()
