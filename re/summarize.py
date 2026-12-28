import re,sys,struct
binp=sys.argv[1]; asm=sys.argv[2]
data=open(binp,'rb').read()
def cstr(a):
    e=data.index(b'\0',a); return data[a:e].decode('utf8','replace')
lines=open(asm).read().splitlines()
# jump table at 0x3c04, 0x17 entries from 'b'
base=0x3c04
print("JUMP TABLE:")
for i in range(0x17):
    off=struct.unpack_from('<i',data,base+4*i)[0]
    print("  '%c' -> %x"%(0x62+i,base+off))
for i,l in enumerate(lines):
    m=re.search(r'#\s*([0-9a-f]+) <_IO_stdin_used',l)
    if m and 'lea' in l:
        a=int(m.group(1),16)
        if 0x32a0<=a<0x3c04: print("%s  STR %r"%(l.split(':')[0].strip(),cstr(a)))
    if 'cmp' in l and 'rbp-0x2' in l and '0xffffffff' in l: print(l.strip())
    if 'usb_control_msg' in l:
        regs={}
        ctx=[]
        for j in range(i-1,max(i-40,0),-1):
            s=lines[j]
            mm=re.search(r'\t(mov|lea|or|movzx|shl|add|sub)\s+(edx|ecx|r8d|esi),(.*)',s)
            if mm and mm.group(2) not in regs:
                regs[mm.group(2)]=mm.group(1)+' '+mm.group(3).strip()
            if 'call' in s or 'jmp' in s or re.search(r'\tj[a-z]+ ',s): break
        const=all(re.match(r'mov 0x',regs.get(r,'?')) for r in ('edx','ecx','r8d'))
        print("%s  CTRL req=%s val=%s idx=%s%s"%(l.split(':')[0].strip(),regs.get('edx'),regs.get('ecx'),regs.get('r8d'),'' if const else '   <-- dynamic'))
