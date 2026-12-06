#include "pgmem.fth"
#include "mkfs.fth"

#define V	0x01
#define L	0x02
#define R	0x04	
#define W	0x08
#define X	0x10	
#define U	0x20	
#define VLURX 0x37

pgmem.init
variable vm_root 94 allot \ 64 слова L1 + запас для выравнивания

: root ( -- pa )
    vm_root 127 + 0xFFFFFF80 and \ ближайший кратный восьми адрес
;

: _clear_pages ( pa n -- )
\ очисить n страниц 
    128 * over +
    begin over over < while
        over 0 swap !
        swap 4 + swap
    repeat
    drop drop
;

: _next_table ( pte_addr -- pa ) 
\ из l1 в l2 или из l2 в l3
    dup @ V and 0= if
        4 pgmem.allocate_pages dup -1 = if trap_abort then
        dup 128 * 4 _clear_pages
        16 << V or over !
    then
    @ 16 >> 7 <<
;

: page_fault ( -- ) \ это сискол
    fault_cause 1 <> if trap_abort then
    fault_access 2 = if trap_abort then

    root fault_va 21 >> 0x3F and cells + _next_table \ L1 -> L2
    fault_va 14 >> 0x7F and cells + _next_table      \ L2 -> L3
    fault_va 7 >> 0x7F and cells +                   \ L3[i]

    dup @ V and if trap_abort then
    pgmem.allocate_page dup -1 = if trap_abort then \номер старницы
    
    dup 128 * 1 _clear_pages
    16 << V or L or R or W or U or swap !
    tlb_flush
    trap_ret
;

: valloc ( va -- pa )
    dup root swap 21 >> 0x3F and cells + _next_table    \ L1 -> L2
    over 14 >> 0x7F and cells + _next_table     \ L2 -> L3
    swap 7 >> 0x7F and cells +                  \ L3[i]
;

: _read_page_from_disk_to_pa ( pa start end -- )
    >r
    begin
        dup r@ <
    while
        dup mkfs.read_word >r
        over r> swap !
        4 + swap 4 + swap
    repeat
    r> drop drop drop
;

variable load_l3
: prepare_load_tables ( -- status )
    8 pgmem.allocate_pages dup -1 = if exit then

    dup 128 * >r                  \ физический адрес L2
    r@ 8 _clear_pages             \ обнуляем обе таблицы
    dup 16 << V or root !         \ L1[0] указывает на L2

    4 + dup 128 * load_l3 !       \ сохраняем физический адрес L3
    16 << V or r> !               \ L2[0] указывает на L3
    0
;
variable load_disk
variable load_left
variable load_va

: load_program ( start_prog size -- status )
    dup 0 <= if drop drop -1 exit then
    dup 16384 > if drop drop -1 exit then \ предел одной L3

    load_left !
    load_disk !
    0 load_va !

    begin load_left @ 0 > while
        pgmem.allocate_page dup -1 = if drop -1 exit then

        load_left @ dup 128 > if drop 128 then >r \ байт в этом кадре
        dup 128 * dup 1 _clear_pages              \ pgnum pa
        load_disk @ dup r@ + _read_page_from_disk_to_pa

        16 << 0x37 or                             \ V/L/R/X/U
        load_l3 @ load_va @ 7 >> cells + !

        load_disk @ r@ + load_disk !
        load_left @ r> - load_left !
        load_va @ 128 + load_va !
    repeat

    tlb_flush
    0
;

: init
    root set_ptbr
    ' page_fault set_fault_vector
    vm.prepare_load_tables 0 <> if halt then
;
