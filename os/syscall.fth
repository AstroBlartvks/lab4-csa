variable syscall_base

: init_syscalls
    4 pgmem.allocate_pages
    dup -1 = if drop halt then

    dup set_syscall_page
    128 * dup syscall_base !
    4 vm._clear_pages
;