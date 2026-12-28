# Reproducing the analysis

The vendor's binaries and firmware, and everything derived from them
(disassembly, decompiled code), are not kept in this repository. To regenerate
them:

1. Fetch the sources into `vendor/`:

       git clone --depth 1 --filter=blob:none --sparse https://github.com/minershive/hiveos-linux.git vendor/hiveos-linux
       git -C vendor/hiveos-linux sparse-checkout set hive/opt/octofan
       git clone --depth 1 https://github.com/Zutfen-LLC/octominer-x12-drivers.git vendor/octominer-x12-drivers

2. Disassemble `main` of the HiveOS CLI and list every USB request it sends:

       objdump -d -M intel --no-show-raw-insn vendor/hiveos-linux/hive/opt/octofan/fan_controller_cli \
           --start-address=0x11ae --stop-address=0x3d00 > re/main.asm
       python3 -I re/summarize.py vendor/hiveos-linux/hive/opt/octofan/fan_controller_cli re/main.asm

   `summarize2.py` does the same for the static build in
   `vendor/octominer-x12-drivers/octofan/` (arguments: binary, disassembly,
   then the `.rodata` address, file offset and size from `readelf -S`).

3. Decompile either CLI with REA and Ghidra 12.2:

       rea decompile <path to fan_controller_cli> --procedure main --format json --detail complete

4. Firmware (ATmega324PB, S-record despite the `.hex` name):

       objcopy -I srec -O binary vendor/hiveos-linux/hive/opt/octofan/firmware_09.hex re/firmware_09.bin
       avr-objdump -D -b binary -m avr:5 re/firmware_09.bin > re/firmware_09.asm

   The USB request dispatcher starts at byte offset 0x215e and the watchdog
   state machine is in the main loop around 0x1f24.

The addresses above are for the HiveOS CLI with sha256
`0db34fe6c378e834b21b15b2d1127254da2ff357687603f463f2270f6cbf309d`.
