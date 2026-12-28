import re,sys
binp,asm,ro_addr,ro_off,ro_size=sys.argv[1],sys.argv[2],int(sys.argv[3],16),int(sys.argv[4],16),int(sys.argv[5],16)
data=open(binp,'rb').read()
def cstr(a):
    o=a-ro_addr+ro_off; e=data.index(b'\0',o); return data[o:e].decode('utf8','replace')
lines=open(asm).read().splitlines()
for i,l in enumerate(lines):
    m=re.search(r'\tmov\s+(edi|esi),0x([0-9a-f]+)$',l)
    if m:
        a=int(m.group(2),16)
        if ro_addr<=a<ro_addr+ro_size:
            s=cstr(a)
            if len(s)>1: print("%s  STR %r"%(l.split(':')[0].strip(),s))
    if 'call' in l and 'usb_control_msg' in l:
        regs={}
        for j in range(i-1,max(i-40,0),-1):
            s=lines[j]
            mm=re.search(r'\t(mov|lea|or|movzx|shl|add|sub)\s+(edx|ecx|r8d|esi),(.*)',s)
            if mm and mm.group(2) not in regs: regs[mm.group(2)]=mm.group(1)+' '+mm.group(3).strip()
            if 'call' in s or 'jmp' in s or re.search(r'\tj[a-z]+ ',s): break
        print("%s  CTRL type=%s req=%s val=%s idx=%s"%(l.split(':')[0].strip(),regs.get('esi'),regs.get('edx'),regs.get('ecx'),regs.get('r8d')))
