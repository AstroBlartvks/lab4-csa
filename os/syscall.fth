#include "vm.fth"
#include "pgmem.fth"
#include "io.fth"

variable syscall_base

variable syscall_line 63 allot
variable syscall_dst
variable syscall_cap



: _pte_table ( pte_addr -- pa )
    @ dup 0xFFFF and 1 <> if drop 0 exit then
    16 >> 7 <<
;

: _user_write_pa ( va -- pa )
    dup 0 < if drop 0 exit then
    dup 0x08000000 < 0= if drop 0 exit then
    dup 3 and if drop 0 exit then

    >r
    vm.root r@ 21 >> 0x3F and cells + _pte_table
    dup 0= if r> drop exit then
    r@ 14 >> 0x7F and cells + _pte_table
    dup 0= if r> drop exit then
    r@ 7 >> 0x7F and cells + @

    dup 0x2B and 0x2B <> if drop r> drop 0 exit then
    16 >> 7 << r> 127 and +
;

: syscall_readline ( addr capacity 0 0 -- )
    drop drop
    dup 0 <= if drop drop -1 sysret then
    dup 64 > if drop 64 then
    syscall_cap !
    syscall_dst !

    syscall_line io.read_line

    0
    begin
        dup 1+ syscall_cap @ <
        over cells syscall_line + @ 0 <> and
    while
        dup cells syscall_dst @ + _user_write_pa
        dup 0= if drop drop -1 sysret then
        over cells syscall_line + @ swap !
        1+
    repeat

    dup cells syscall_dst @ + _user_write_pa
    dup 0= if drop drop -1 sysret then
    0 swap !
    sysret
;

: sycall_init
    ' syscall_readline syscall_base @ 1 cells + !
;

: init
    4 pgmem.allocate_pages
    dup -1 = if drop halt then

    dup set_syscall_page
    128 * dup syscall_base !
    4 vm._clear_pages
    sycall_init
;