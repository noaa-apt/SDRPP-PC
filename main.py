import argparse
import ctypes
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

TITLE = "SDR++ Plugin Creator for 1.3.0"
SOURCE_URLS = [
    "https://github.com/AlexandreRouma/SDRPlusPlus/archive/refs/heads/{ref}.zip",
    "https://github.com/AlexandreRouma/SDRPlusPlus/archive/refs/tags/{ref}.zip",
]
VS_BUILDTOOLS_URL = "https://aka.ms/vs/17/release/vs_buildtools.exe"
VCPKG_GIT = "https://github.com/microsoft/vcpkg"
VCPKG_ZIP = "https://github.com/microsoft/vcpkg/archive/refs/heads/master.zip"
VOLK_ZIP = "https://github.com/gnuradio/volk/archive/refs/heads/main.zip"
CPU_FEATURES_ZIP = "https://github.com/google/cpu_features/archive/refs/heads/main.zip"

VCPKG_PACKAGES = ["fftw3", "glfw3", "zstd"]
DEP_INCLUDE_PATTERN = re.compile(r"^(fftw3|GLFW|zstd)/", re.I)
DEP_LIBS = ["fftw3f.lib", "fftw3.lib", "zstd.lib"]

DEFAULT_STEP_TIMEOUT = 600
VCPKG_STEP_TIMEOUT = 5400
ASSUME_YES = False


class Col:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RED = "\033[91m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    CYAN = "\033[96m"
    GRAY = "\033[90m"


def enable_ansi():
    if os.name != "nt":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        h = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(h, ctypes.byref(mode)):
            kernel32.SetConsoleMode(h, mode.value | 0x0004)
    except Exception:
        pass


_STEPS = []
_STEP_INDEX = {}


def panel_init(names):
    global _STEPS, _STEP_INDEX
    _STEPS = [{"name": n, "status": "pending", "detail": ""} for n in names]
    _STEP_INDEX = {n: i for i, n in enumerate(names)}
    panel_draw(clear=True)


def panel_set(name, status, detail=""):
    i = _STEP_INDEX.get(name)
    if i is None:
        return
    _STEPS[i]["status"] = status
    if detail is not None:
        _STEPS[i]["detail"] = detail
    panel_draw(clear=True)


def _status_cell(st):
    if st == "done":
        return f"{Col.GREEN}{Col.BOLD}Done{Col.RESET}   "
    if st == "running":
        return f"{Col.YELLOW}{Col.BOLD}Running{Col.RESET}"
    if st == "failed":
        return f"{Col.RED}{Col.BOLD}Failed{Col.RESET} "
    if st == "skipped":
        return f"{Col.GRAY}Skip{Col.RESET}   "
    return f"{Col.RED}Undone{Col.RESET} "


def panel_draw(clear=False):
    width = 62
    if clear:
        sys.stdout.write("\033[H\033[J")
    top = "┌" + "─" * width + "┐"
    mid = "├" + "─" * width + "┤"
    bot = "└" + "─" * width + "┘"

    def row(plain, colored=None):
        pad = width - len(plain)
        if pad < 0:
            plain = plain[:width]
            pad = 0
        body = colored if colored is not None else plain
        return f"│{body}{' ' * pad}│"

    lines = [top]
    lines.append(row(f"  {TITLE}", f"  {Col.GREEN}{Col.BOLD}{TITLE}{Col.RESET}"))
    lines.append(mid)
    lines.append(row("  Step                                      Status"))
    lines.append(mid)
    for s in _STEPS:
        name = s["name"]
        st = s["status"]
        label = f"  {name}"[:42].ljust(42)
        cell = _status_cell(st)
        plain = f"  {name[:42].ljust(42)}  {st.upper():<7}"
        colored = f"{label}  {cell}"
        lines.append(row(plain, colored))
        if s["detail"] and st in ("running", "failed", "done"):
            d = s["detail"][: width - 4]
            plain_d = f"    {d}"
            col_d = f"    {Col.DIM}{d}{Col.RESET}"
            lines.append(row(plain_d, col_d))
    lines.append(bot)
    sys.stdout.write("\n".join(lines) + "\n")
    sys.stdout.flush()


def log(msg):
    print(f"{Col.GRAY}[*]{Col.RESET} {msg}", flush=True)


def die(msg):
    print(f"\n{Col.RED}[!]{Col.RESET} {msg}", file=sys.stderr)
    sys.exit(1)


def confirm(question):
    if ASSUME_YES:
        return True
    return input(f"[?] {question} [Y/n]: ").strip().lower() in ("", "y", "yes")


def download(url, dest: Path, what=""):
    log(f"Downloading {what or url}")
    req = urllib.request.Request(url, headers={"User-Agent": "sdrpp-plugin-creator"})
    with urllib.request.urlopen(req, timeout=180) as r, open(dest, "wb") as f:
        shutil.copyfileobj(r, f)


def is_sdrpp_dir(p: Path) -> bool:
    return (p / "sdrpp.exe").exists() and (p / "sdrpp_core.dll").exists()


def validate_sdrpp_dir(path: Path) -> Path:
    path = path.expanduser().resolve()
    if not path.is_dir():
        die(f"Not a folder: {path}")
    if not is_sdrpp_dir(path):
        found = None
        for depth_glob in ("*", "*/*", "*/*/*"):
            for child in path.glob(depth_glob):
                if child.is_dir() and is_sdrpp_dir(child):
                    found = child
                    break
            if found:
                break
        if not found:
            die(
                f"{path} does not contain an SDR++ install "
                f"(need sdrpp.exe and sdrpp_core.dll)."
            )
        path = found
    (path / "modules").mkdir(exist_ok=True)
    log(f"SDR++ folder: {path}")
    return path


def clean_path_input(v: str) -> str:
    v = v.strip().strip('"').strip("'")
    if v.lower().startswith("search-ms:"):
        m = re.search(r"location:([^&]+)", v, re.I)
        if m:
            v = urllib.parse.unquote(m.group(1))
    elif v.lower().startswith("file:///"):
        v = urllib.parse.unquote(v[8:]).replace("/", "\\")
    return v


def ask_path(prompt: str) -> str:
    while True:
        v = input(prompt).strip()
        if v.lower().startswith(("http://", "https://")):
            return v
        v = clean_path_input(v)
        if v:
            return v
        print("[!] Nothing entered.")


def fetch_plugin_source(src: str, work: Path) -> Path:
    if re.match(r"^https?://", src, re.I):
        m = re.match(r"^https?://github\.com/([^/]+)/([^/]+)/blob/(.+)$", src)
        if m:
            src = (
                f"https://raw.githubusercontent.com/"
                f"{m.group(1)}/{m.group(2)}/{m.group(3)}"
            )
        name = os.path.basename(src.split("?")[0]) or "plugin.cpp"
        if not name.lower().endswith((".cpp", ".cc", ".cxx")):
            name += ".cpp"
        dest = work / name
        download(src, dest, src)
        return dest
    p = Path(src.strip('"')).expanduser().resolve()
    if not p.is_file():
        die(f"Plugin file not found: {p}")
    dest = work / p.name
    shutil.copy2(p, dest)
    return dest


def inspect_plugin(cpp: Path):
    text = cpp.read_text(encoding="utf-8", errors="replace")
    if "SDRPP_MOD_INFO" not in text:
        print("[!] Warning: no SDRPP_MOD_INFO found.")
        return None
    m = re.search(
        r"SDRPP_MOD_INFO\s*\{\s*(?:/\*.*?\*/)?\s*\"([^\"]+)\"", text, re.S
    )
    name = m.group(1) if m else None
    if name:
        log(f"Detected module name: {name}")
    return name


def find_vcvars():
    pf = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    vswhere = Path(pf) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
    if not vswhere.exists():
        return None
    out = subprocess.run(
        [
            str(vswhere),
            "-latest",
            "-products",
            "*",
            "-requires",
            "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
            "-property",
            "installationPath",
        ],
        capture_output=True,
        text=True,
    ).stdout.strip()
    if not out:
        return None
    v = Path(out) / "VC" / "Auxiliary" / "Build" / "vcvars64.bat"
    return v if v.exists() else None


def install_msvc(cache: Path):
    log("MSVC C++ compiler not found.")
    if not confirm("Install Visual Studio Build Tools now?"):
        die("MSVC is required.")
    cache.mkdir(parents=True, exist_ok=True)
    exe = cache / "vs_buildtools.exe"
    download(VS_BUILDTOOLS_URL, exe, "Visual Studio Build Tools installer")
    log("Installing (admin prompt may appear)...")
    ps = (
        f"$p = Start-Process -FilePath '{exe}' -Verb RunAs -Wait -PassThru "
        f"-ArgumentList "
        f"'--quiet','--wait','--norestart','--nocache',"
        f"'--add','Microsoft.VisualStudio.Workload.VCTools',"
        f"'--includeRecommended'; exit $p.ExitCode"
    )
    rc = subprocess.run(["powershell", "-NoProfile", "-Command", ps]).returncode
    if rc not in (0, 3010):
        die(f"Build Tools installer exited with code {rc}.")
    v = find_vcvars()
    if not v:
        die("Build Tools installed but vcvars64.bat not found. Reboot and retry.")
    return v


def get_toolchain(cache: Path):
    v = find_vcvars()
    if v:
        return v
    return install_msvc(cache)


class _FakeResult:
    def __init__(self, returncode, stdout):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = ""


def run_msvc(
    vcvars,
    command,
    work: Path,
    label,
    live=False,
    timeout=DEFAULT_STEP_TIMEOUT,
    heartbeat=10,
):
    bat = work / f"{label}.bat"
    pre = f'call "{vcvars}" >nul\n' if vcvars else ""
    bat.write_text(f"@echo off\n{pre}{command}\n", encoding="utf-8")
    out_file = work / f"{label}.out.txt"

    with open(out_file, "wb") as f:
        proc = subprocess.Popen(
            ["cmd", "/c", str(bat)],
            stdout=f,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            cwd=work,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )

    def _kill_tree():
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True,
        )

    start = time.monotonic()
    last_size = 0
    last_print = start
    try:
        while True:
            ret = proc.poll()
            try:
                size = out_file.stat().st_size
            except FileNotFoundError:
                size = 0
            now = time.monotonic()
            if size > last_size:
                if live:
                    with open(out_file, "r", encoding="utf-8", errors="replace") as rf:
                        rf.seek(last_size)
                        sys.stdout.write(rf.read())
                        sys.stdout.flush()
                else:
                    log(f"'{label}' output... ({size} bytes)")
                last_size = size
                last_print = now
            elif ret is None and (now - last_print) >= heartbeat:
                log(f"still running '{label}'... ({int(now - start)}s)")
                last_print = now
            if ret is not None:
                break
            if now - start > timeout:
                _kill_tree()
                partial = (
                    out_file.read_text(encoding="utf-8", errors="replace")
                    if out_file.exists()
                    else ""
                )
                die(f"Step '{label}' timed out after {timeout}s.\n{partial[-1500:]}")
            time.sleep(0.5)
    except KeyboardInterrupt:
        _kill_tree()
        raise

    text = out_file.read_text(encoding="utf-8", errors="replace")
    return _FakeResult(proc.returncode, text)


def _rva_to_offset(rva, sections):
    for vaddr, vsize, praw, rawsize in sections:
        if vaddr <= rva < vaddr + max(vsize, rawsize):
            return praw + (rva - vaddr)
    return None


def _read_cstr(data: bytes, offset: int) -> str:
    end = data.index(b"\0", offset)
    return data[offset:end].decode("ascii", errors="replace")


def pe_export_names(dll_path: Path):
    data = dll_path.read_bytes()
    if data[:2] != b"MZ":
        die(f"{dll_path} is not a PE file.")
    e_lfanew = struct.unpack_from("<I", data, 0x3C)[0]
    if data[e_lfanew : e_lfanew + 4] != b"PE\0\0":
        die(f"{dll_path} is not a PE file.")
    file_header_offset = e_lfanew + 4
    (
        _machine,
        num_sections,
        _ts,
        _ptr_sym,
        _num_sym,
        opt_hdr_size,
        _chars,
    ) = struct.unpack_from("<HHIIIHH", data, file_header_offset)
    opt_header_offset = file_header_offset + 20
    magic = struct.unpack_from("<H", data, opt_header_offset)[0]
    if magic == 0x10B:
        fixed_size = 96
    elif magic == 0x20B:
        fixed_size = 112
    else:
        die(f"Unsupported PE magic {hex(magic)}")
    export_rva, _ = struct.unpack_from("<II", data, opt_header_offset + fixed_size)
    if export_rva == 0:
        return []
    section_header_offset = opt_header_offset + opt_hdr_size
    sections = []
    for i in range(num_sections):
        off = section_header_offset + i * 40
        vsize, vaddr, rawsize, praw = struct.unpack_from("<IIII", data, off + 8)
        sections.append((vaddr, vsize, praw, rawsize))
    export_offset = _rva_to_offset(export_rva, sections)
    if export_offset is None:
        die(f"Bad export directory in {dll_path}")
    (
        _c,
        _t,
        _ma,
        _mi,
        _nr,
        _b,
        _nf,
        num_names,
        _af,
        addr_names_rva,
        _ao,
    ) = struct.unpack_from("<IIHHIIIIIII", data, export_offset)
    names_table_off = _rva_to_offset(addr_names_rva, sections)
    if names_table_off is None:
        die(f"Bad export names in {dll_path}")
    names = []
    for i in range(num_names):
        name_rva = struct.unpack_from("<I", data, names_table_off + i * 4)[0]
        name_off = _rva_to_offset(name_rva, sections)
        if name_off is not None:
            names.append(_read_cstr(data, name_off))
    return names


def make_import_lib_from_dll(dll: Path, out_lib: Path, vcvars, work: Path, label: str):
    names = pe_export_names(dll)
    if not names:
        die(f"No exports in {dll}")
    deffile = work / f"{label}.def"
    deffile.write_text(
        f"LIBRARY {dll.stem}\nEXPORTS\n" + "\n".join(names) + "\n",
        encoding="utf-8",
    )
    r = run_msvc(
        vcvars,
        f'lib /nologo /def:"{deffile}" /machine:x64 /out:"{out_lib}"',
        work,
        f"mklib_{label}",
    )
    if not out_lib.exists():
        die(f"Failed to generate {out_lib.name}\n{r.stdout}")
    log(f"Generated {out_lib.name} ({len(names)} exports) from {dll.name}")
    return out_lib


def find_volk_dll(sdrpp: Path):
    candidates = list(sdrpp.glob("volk.dll")) + list(sdrpp.glob("volk*.dll"))
    candidates += list(sdrpp.glob("**/volk.dll")) + list(sdrpp.glob("**/volk*.dll"))
    seen, uniq = set(), []
    for c in candidates:
        k = str(c.resolve()).lower()
        if k not in seen:
            seen.add(k)
            uniq.append(c)
    for c in uniq:
        if c.name.lower() == "volk.dll":
            return c
    return uniq[0] if uniq else None


def _find_volk_lib(root: Path):
    libdir = root / "lib"
    if not libdir.exists():
        return None
    for p in [libdir / "volk.lib"] + list(libdir.glob("volk*.lib")):
        if p.exists():
            return p
    return None


def ensure_gnuradio_volk(sdrpp: Path, vcvars, work: Path, cache: Path):
    def finish(include, preferred_lib=None):
        dll = find_volk_dll(sdrpp)
        if dll:
            out_lib = work / "volk.lib"
            make_import_lib_from_dll(dll, out_lib, vcvars, work, "volk")
            return include, out_lib
        if preferred_lib and preferred_lib.exists():
            return include, preferred_lib
        die("VOLK headers OK but no volk.dll/lib to link.")

    pothos = Path(r"C:\Program Files\PothosSDR")
    if (pothos / "include" / "volk" / "volk.h").exists():
        log("Using VOLK from PothosSDR")
        return finish(pothos / "include", _find_volk_lib(pothos))

    inst = cache / "gnuradio_volk_install"
    if (inst / "include" / "volk" / "volk.h").exists():
        log(f"Using cached VOLK at {inst}")
        return finish(inst / "include", _find_volk_lib(inst))

    log("Building GNU Radio VOLK from source (first time only)...")
    if not shutil.which("cmake"):
        die("Need CMake or PothosSDR for VOLK headers.")

    src_root = cache / "gnuradio_volk_src"
    if not (src_root / "CMakeLists.txt").exists():
        zpath = cache / "volk-main.zip"
        if not zpath.exists():
            download(VOLK_ZIP, zpath, "GNU Radio VOLK source")
        tmp = cache / "volk_extract"
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
        with zipfile.ZipFile(zpath) as zf:
            zf.extractall(tmp)
        if src_root.exists():
            shutil.rmtree(src_root, ignore_errors=True)
        shutil.move(str(next(tmp.iterdir())), str(src_root))
        shutil.rmtree(tmp, ignore_errors=True)

    cf = src_root / "cpu_features"
    if not (cf / "CMakeLists.txt").exists():
        log("Fetching cpu_features...")
        if shutil.which("git"):
            subprocess.run(
                ["git", "submodule", "update", "--init", "--recursive"],
                cwd=str(src_root),
                check=False,
            )
        if not (cf / "CMakeLists.txt").exists():
            cfz = cache / "cpu_features.zip"
            if not cfz.exists():
                download(CPU_FEATURES_ZIP, cfz, "cpu_features")
            cftmp = cache / "cf_extract"
            if cftmp.exists():
                shutil.rmtree(cftmp, ignore_errors=True)
            with zipfile.ZipFile(cfz) as zf:
                zf.extractall(cftmp)
            if cf.exists():
                shutil.rmtree(cf, ignore_errors=True)
            shutil.move(str(next(cftmp.iterdir())), str(cf))
            shutil.rmtree(cftmp, ignore_errors=True)

    try:
        subprocess.run(
            [sys.executable, "-c", "import mako"],
            check=True,
            capture_output=True,
        )
    except Exception:
        log("Installing mako...")
        r = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--user", "mako"],
            capture_output=True,
            text=True,
        )
        if r.returncode != 0:
            die("pip install mako failed")

    build_dir = cache / "gnuradio_volk_build"
    build_dir.mkdir(parents=True, exist_ok=True)
    inst.mkdir(parents=True, exist_ok=True)

    r = run_msvc(
        vcvars,
        f'cmake -S "{src_root}" -B "{build_dir}" -DCMAKE_BUILD_TYPE=Release '
        f'-DCMAKE_INSTALL_PREFIX="{inst}" -DENABLE_TESTING=OFF -DENABLE_ORC=OFF -A x64',
        work,
        "volk_cmake",
        live=True,
        timeout=VCPKG_STEP_TIMEOUT,
    )
    if r.returncode != 0:
        die("VOLK cmake failed.\n" + r.stdout[-3000:])

    r = run_msvc(
        vcvars,
        f'cmake --build "{build_dir}" --config Release --target INSTALL -j',
        work,
        "volk_build",
        live=True,
        timeout=VCPKG_STEP_TIMEOUT,
    )
    if r.returncode != 0 or not (inst / "include" / "volk" / "volk.h").exists():
        r2 = run_msvc(
            vcvars,
            f'cmake --build "{build_dir}" --config Release --target install -j',
            work,
            "volk_build2",
            live=True,
            timeout=VCPKG_STEP_TIMEOUT,
        )
        if r2.returncode != 0 or not (inst / "include" / "volk" / "volk.h").exists():
            die("VOLK build failed.\n" + (r2.stdout or r.stdout)[-3000:])

    log(f"VOLK installed to {inst}")
    return finish(inst / "include", _find_volk_lib(inst))


def find_include_dirs(sdrpp: Path, ref: str, cache: Path, extra, source_zip=None):
    dirs = []
    hit = sdrpp / "include" / "module.h"
    if not hit.exists():
        found = list(sdrpp.rglob("module.h"))
        hit = found[0] if found else None
    if hit:
        log(f"Using SDR++ headers from {hit.parent}")
        dirs += [hit.parent, hit.parent / "imgui"]
    else:
        cache.mkdir(parents=True, exist_ok=True)
        if source_zip:
            zpath = Path(source_zip.strip('"')).expanduser().resolve()
            if not zpath.is_file():
                die(f"Source zip not found: {zpath}")
            ref = zpath.stem
        else:
            log(f"Fetching SDR++ '{ref}' headers from GitHub")
            zpath = cache / f"sdrpp-{ref}.zip"
            if not zpath.exists():
                ok = False
                for url in SOURCE_URLS:
                    try:
                        download(url.format(ref=ref), zpath, f"SDR++ source ({ref})")
                        ok = True
                        break
                    except Exception:
                        zpath.unlink(missing_ok=True)
                if not ok:
                    die(f"Could not download SDR++ source for '{ref}'")
            log(
                "Note: headers from repo may differ slightly from your 1.3.0 binary"
            )
        root = cache / f"src-{ref}"
        if not root.exists():
            with zipfile.ZipFile(zpath) as z:
                z.extractall(root)
        core = next(root.glob("*/core/src"), None)
        if not core:
            die("Downloaded source missing core/src")
        dirs += [core, core / "imgui"]
    dirs += [Path(e) for e in extra]
    return [d for d in dirs if d.exists()]


def ensure_import_lib(sdrpp: Path, vcvars, work: Path) -> Path:
    for cand in [sdrpp / "sdrpp_core.lib", sdrpp / "lib" / "sdrpp_core.lib"] + list(
        sdrpp.rglob("sdrpp_core.lib")
    ):
        if cand.exists():
            log(f"Using {cand}")
            return cand
    log("Generating sdrpp_core.lib from sdrpp_core.dll")
    return make_import_lib_from_dll(
        sdrpp / "sdrpp_core.dll",
        work / "sdrpp_core.lib",
        vcvars,
        work,
        "sdrpp_core",
    )


def ensure_vcpkg_deps(cache: Path, vcvars, work: Path):
    root = cache / "vcpkg"
    vcpkg = root / "vcpkg.exe"
    log("Setting up fftw3/glfw3/zstd via vcpkg...")
    if not vcpkg.exists():
        cache.mkdir(parents=True, exist_ok=True)
        if not root.exists():
            if shutil.which("git"):
                subprocess.run(
                    ["git", "clone", "--depth", "1", VCPKG_GIT, str(root)],
                    check=True,
                )
            else:
                z = cache / "vcpkg.zip"
                download(VCPKG_ZIP, z, "vcpkg")
                tmp = cache / "vcpkg_extract"
                with zipfile.ZipFile(z) as zf:
                    zf.extractall(tmp)
                shutil.move(str(next(tmp.iterdir())), str(root))
                shutil.rmtree(tmp, ignore_errors=True)
        r = run_msvc(
            vcvars,
            f'call "{root}\\bootstrap-vcpkg.bat" -disableMetrics',
            work,
            "bootstrap",
            live=True,
            timeout=VCPKG_STEP_TIMEOUT,
        )
        if r.returncode != 0 or not vcpkg.exists():
            die("vcpkg bootstrap failed")
    pk = " ".join(f"{p}:x64-windows" for p in VCPKG_PACKAGES)
    r = run_msvc(
        vcvars,
        f'"{vcpkg}" install {pk} --disable-metrics',
        work,
        "vcpkg",
        live=True,
        timeout=VCPKG_STEP_TIMEOUT,
    )
    inst = root / "installed" / "x64-windows"
    if r.returncode != 0 or not (inst / "include").exists():
        die("vcpkg install failed")
    libs = [inst / "lib" / n for n in DEP_LIBS if (inst / "lib" / n).exists()]
    return inst / "include", libs


def build(cpp: Path, out_name, includes, libs, vcvars, work: Path, extra_flags):
    out_dll = work / f"{out_name}.dll"
    inc = " ".join(f'/I"{d}"' for d in includes)
    linklibs = " ".join(f'"{l}"' for l in libs)
    cmd = (
        f"cl /nologo /LD /std:c++17 /EHsc /O2 /MD /bigobj "
        f"/D_USE_MATH_DEFINES /DNOMINMAX /DWIN32_LEAN_AND_MEAN "
        f'{inc} {" ".join(extra_flags)} "{cpp}" '
        f'/Fe:"{out_dll}" /Fo:"{work}\\\\" '
        f"/link /NOLOGO /MACHINE:X64 {linklibs}"
    )
    r = run_msvc(vcvars, cmd, work, "build")
    return (r.returncode == 0 and out_dll.exists()), out_dll, r.stdout


def install(dll: Path, sdrpp: Path) -> Path:
    dest = sdrpp / "modules" / dll.name
    if dest.exists():
        bak = dest.with_suffix(".dll.bak")
        shutil.copy2(dest, bak)
        log(f"Backed up existing module to {bak.name}")
    shutil.copy2(dll, dest)
    log(f"Installed: {dest}")
    return dest


def register(sdrpp: Path, module_name: str):
    cfg = sdrpp / "config.json"
    if not cfg.exists():
        print(
            "[i] No config.json yet. Run SDR++ once, then re-run to auto-register."
        )
        return
    try:
        data = json.loads(cfg.read_text(encoding="utf-8"))
    except Exception:
        print("[!] config.json unreadable; skip register.")
        return
    inst = data.setdefault("moduleInstances", {})
    if module_name in inst:
        log(f"Instance '{module_name}' already registered")
        return
    shutil.copy2(cfg, sdrpp / "config.json.bak")
    inst[module_name] = {"module": module_name, "enabled": True}
    cfg.write_text(json.dumps(data, indent=2), encoding="utf-8")
    log(f"Registered '{module_name}' in config.json")


def sdrpp_running() -> bool:
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq sdrpp.exe"],
            capture_output=True,
            text=True,
        ).stdout
        return "sdrpp.exe" in out.lower()
    except Exception:
        return False


def _needs_vcpkg(compiler_out: str) -> bool:
    missing = re.findall(r"C1083:.*?'([^']+)'", compiler_out)
    for m in missing:
        norm = m.replace("\\", "/")
        if DEP_INCLUDE_PATTERN.match(norm):
            return True
        low = norm.lower()
        if low.startswith(("fftw", "glfw", "zstd")):
            return True
    return False


def run(args):
    global ASSUME_YES
    ASSUME_YES = args.yes
    enable_ansi()

    if os.name != "nt":
        die("Windows only (sdrpp_windows_x64).")

    panel_init(
        [
            "Validate SDR++ folder",
            "Load plugin source",
            "MSVC x64 toolchain",
            "SDR++ headers",
            "sdrpp_core import lib",
            "GNU Radio VOLK",
            "Compile plugin (x64)",
            "Install module DLL",
            "Register in config.json",
        ]
    )

    sdrpp_in = args.sdrpp or ask_path("Path to your sdrpp_windows_x64 folder: ")
    plugin_in = args.plugin or ask_path("Path or link to the plugin .cpp file: ")

    panel_set("Validate SDR++ folder", "running")
    sdrpp = validate_sdrpp_dir(Path(clean_path_input(sdrpp_in)))
    panel_set("Validate SDR++ folder", "done", str(sdrpp))

    if sdrpp_running():
        print(
            f"{Col.YELLOW}[!] SDR++ is running. Close it for a clean install.{Col.RESET}"
        )
        if not confirm("Continue anyway?"):
            sys.exit(0)

    work = Path(tempfile.mkdtemp(prefix="sdrpp_plugin_"))
    cache = (
        Path(os.environ.get("LOCALAPPDATA", tempfile.gettempdir()))
        / "sdrpp_plugin_creator"
    )
    try:
        panel_set("Load plugin source", "running")
        cpp = fetch_plugin_source(plugin_in, work)
        mod_name = inspect_plugin(cpp)
        out_name = re.sub(r"[^\w\-]", "_", args.name or mod_name or cpp.stem)
        panel_set("Load plugin source", "done", out_name)

        panel_set("MSVC x64 toolchain", "running")
        vcvars = get_toolchain(cache)
        if not vcvars:
            die("vcvars64.bat not found. Cannot force x64.")
        log(f"Using {vcvars}")
        panel_set("MSVC x64 toolchain", "done")

        panel_set("SDR++ headers", "running")
        includes = find_include_dirs(
            sdrpp, args.source_ref, cache, args.include, args.source_zip
        )
        panel_set("SDR++ headers", "done")

        panel_set("sdrpp_core import lib", "running")
        lib_core = ensure_import_lib(sdrpp, vcvars, work)
        panel_set("sdrpp_core import lib", "done")

        panel_set("GNU Radio VOLK", "running")
        volk_inc, volk_lib = ensure_gnuradio_volk(sdrpp, vcvars, work, cache)
        includes.append(volk_inc)
        panel_set("GNU Radio VOLK", "done")

        libs = [lib_core, volk_lib]
        flags = args.flags.split()

        panel_set("Compile plugin (x64)", "running")
        ok, dll, out = build(cpp, out_name, includes, libs, vcvars, work, flags)

        if not ok and _needs_vcpkg(out):
            log("Missing fftw/glfw/zstd headers. Fetching via vcpkg")
            inc, deplibs = ensure_vcpkg_deps(cache, vcvars, work)
            includes.append(inc)
            libs += deplibs
            ok, dll, out = build(cpp, out_name, includes, libs, vcvars, work, flags)

        if not ok:
            panel_set("Compile plugin (x64)", "failed")
            print(out)
            if "x64" in out and "x86" in out:
                die("Still compiling as x86. vcvars64 was not applied correctly.")
            die("Build failed. Compiler/linker output is above.")
        panel_set("Compile plugin (x64)", "done")

        panel_set("Install module DLL", "running")
        install(dll, sdrpp)
        panel_set("Install module DLL", "done")

        if not args.no_register and mod_name:
            panel_set("Register in config.json", "running")
            register(sdrpp, mod_name)
            panel_set("Register in config.json", "done")
        else:
            panel_set("Register in config.json", "skipped")

        print(f"\n{Col.GREEN}{Col.BOLD}Done.{Col.RESET} Start SDR++ to use your plugin.")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description=TITLE)
    ap.add_argument("-s", "--sdrpp", help="Path to sdrpp_windows_x64 folder")
    ap.add_argument("-p", "--plugin", help="Path or URL of the plugin .cpp")
    ap.add_argument("-y", "--yes", action="store_true")
    ap.add_argument("-n", "--name", help="Output DLL name")
    ap.add_argument("--no-register", action="store_true")
    ap.add_argument("-i", "--include", action="append", default=[])
    ap.add_argument("--flags", default="")
    ap.add_argument("--source-ref", default="master")
    ap.add_argument("--source-zip", help="Local SDR++ source zip")
    args = ap.parse_args()
    interactive = len(sys.argv) == 1
    try:
        run(args)
    except KeyboardInterrupt:
        print("\nCancelled.")
    except SystemExit as e:
        if interactive:
            input("\nPress Enter to finish")
        raise e
    if interactive:
        input("\nPress Enter to finish")
if __name__ == "__main__":
    main()
