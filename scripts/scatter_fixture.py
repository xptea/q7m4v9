"""Generate a small C++ project to exercise the same CI handoff as CEF."""
from pathlib import Path
import sys

def create(root, *, fake=False, parts=8):
    win = sys.platform == 'win32'
    ext = 'obj' if win else 'o'
    (root / 'obj').mkdir(parents=True, exist_ok=True)
    # No platform SDK is needed to exercise the graph and failure paths locally.
    if fake:
        Path(root / 'fake.py').write_text(
            "from pathlib import Path\nimport sys\n"
            "assert all(Path(f).is_file() for f in sys.argv[2:])\n"
            "Path(sys.argv[1]).write_text('built')\n")
        compile_cmd = link_cmd = f'"{sys.executable}" fake.py $out $in'
    else:
        compile_cmd = 'clang++ -O2 -MMD -MF $out.d -c $in -o $out'
        link_cmd = 'clang++ $in -o $out'
    dep = '' if fake else '  depfile = $out.d\n  deps = gcc\n'
    (root / 'build.ninja').write_text(
        f'rule gen\n  command = "{sys.executable}" gen.py\n'
        f'rule cxx\n  command = {compile_cmd}\n  description = CXX $out\n{dep}'
        f'rule link\n  command = {link_cmd}\n'
        'build generated.h: gen gen.py\n'
        'subninja obj/objects.ninja\n'
        'build check: phony demo.exe\n')
    (root / 'gen.py').write_text(
        "from pathlib import Path\nPath('generated.h').open('x').write('#define SALT 11\\n')\n")
    objects = []
    edges = []
    for i in range(parts):
        obj = f'obj/part{i}.{ext}'
        objects.append(obj)
        edges.append(f'build {obj}: cxx part{i}.cpp || generated.h\n  defines = -DTEST\n')
        (root / f'part{i}.cpp').write_text(
            '#include "generated.h"\n' + f'int value{i}() {{ return SALT + {i}; }}\n')
    expected = sum(11 + i for i in range(parts))
    (root / 'main.cpp').write_text(
        ''.join(f'int value{i}();\n' for i in range(parts)) +
        'int main() { return (' + ' + '.join(f'value{i}()' for i in range(parts)) +
        f') != {expected}; }}\n')
    # Exercise the scheduling bottleneck on real hosts. Only main needs the
    # stamp. Preparing the stamp upfront would build six objects on one VM.
    prerequisite = ""
    if not fake:
        (root / 'ready.py').write_text(
            "from pathlib import Path\nimport sys\n"
            "assert all(Path(obj).stat().st_size for obj in sys.argv[1:])\n"
            "Path('parts.ready').touch()\n")
        edges.append(f'rule finish_parts\n  command = "{sys.executable}" ready.py $in\n')
        edges.append('build parts.ready: finish_parts ' + ' '.join(objects[:6]) + '\n')
        prerequisite = ' || parts.ready'
    edges.append(f'build obj/main.{ext}: cxx main.cpp{prerequisite}\n')
    edges.append('build demo.exe: link ' + ' '.join(objects) + f' obj/main.{ext}\n')
    # A target outside the requested closure must never be built.
    edges.append(f'build obj/unrelated.{ext}: cxx nonexistent.cpp\n')
    (root / 'obj/objects.ninja').write_text(''.join(edges))


if __name__ == "__main__":
    create(Path.cwd())
