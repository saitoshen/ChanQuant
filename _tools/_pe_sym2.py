import sys
import pefile

def nearest(path, rvas):
    pe = pefile.PE(path, fast_load=True)
    pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY['IMAGE_DIRECTORY_ENTRY_EXPORT']])
    syms = []
    for e in getattr(pe, "DIRECTORY_ENTRY_EXPORT", None).symbols if hasattr(pe, "DIRECTORY_ENTRY_EXPORT") else []:
        syms.append((e.address, e.name.decode() if e.name else f"ord{e.ordinal}"))
    syms.sort()
    print(f"== {path}  导出 {len(syms)} 个")
    for t in rvas:
        before = [s for s in syms if s[0] <= t]
        after = [s for s in syms if s[0] > t]
        b = before[-1] if before else None
        a = after[0] if after else None
        print(f"  RVA 0x{t:x}:")
        if b:
            print(f"    前一个符号 {b[1]} @0x{b[0]:x}  (+0x{t-b[0]:x})")
        if a:
            print(f"    后一个符号 {a[1]} @0x{a[0]:x}  (-0x{a[0]-t:x})")

nearest(r"C:/ProgramData/anaconda3/VCRUNTIME140.dll", [0x5a5a])
nearest(r"C:/ProgramData/anaconda3/Library/bin/Qt6Core.dll", [0x1eeff6, 0x1f83e3])
nearest(r"C:/ProgramData/anaconda3/Library/bin/Qt6Widgets.dll", [0x2c4b40, 0x354d0d, 0x3309cc, 0x3c3906, 0x290ea9, 0x23f97a, 0x3b5070, 0x3c34f4, 0x3c375d, 0x38679d])
nearest(r"C:/ProgramData/anaconda3/Library/bin/shiboken6.cp314-win_amd64.dll", [0x6fe08, 0x2cd80, 0x199b9, 0x22e1e, 0x2e39c])
