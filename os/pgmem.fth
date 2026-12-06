#include "io.fth"

variable pgsz
variable free_pg_addr
variable free_pg_num
variable bitmap
variable start_user_space

static_string pgmem_is_free "Память уже освобождена" 

: _ispgfree ( addr -- flag )
\ 0 - free, 1 - is not free
    dup pgsz @ + 
    dup 0x10000 > if drop drop 1 exit then
    swap 1 cells +

    begin 
        over over >
    while
        dup @ 0 <> if drop drop 1 exit then
        1 cells +
    repeat
    
    drop drop 0
;

: free_page ( pgnum -- )
    dup bitmap @ swap 32 / cells + @ swap dup 32 mod free_pg_num ! 0x80000000

    begin
        free_pg_num @ 0 >
    while
        1 >>
        free_pg_num @ 1 - free_pg_num !
    repeat
    0 swap -

    invert swap free_pg_num ! and 
    bitmap @ free_pg_num @ 32 / cells + !
;

: allocate_page ( -- pgnum)
\ выделяет страницу и возвращает её адрес, если свободных страниц нет, то возвращает -1
    bitmap @
    begin 
        dup @ 0xFFFFFFFF =
    while
        1 cells +
    repeat

    dup start_user_space @ >= if drop -1 exit then

    dup bitmap @ - 8 * swap dup @ 0x80000000 swap \ (b' - b по 4 байта) * 8 = 32 по 2 байта
    0 free_pg_num !

    begin 
        dup 0x80000000 and 0x80000000 =
    while
        1 <<
        swap 1 >> swap
        free_pg_num @ 1 + free_pg_num !
    repeat

    
    drop over @ or swap ! 
    free_pg_num @ + 
    
;

: init
    128 pgsz !
    0x3000 start_user_space ! \ 64 страница

    start_user_space @ 96 cells - bitmap ! \ 64 * 4 = 256 байт = 512 бит = 512 страниц блять сюда писать нельзя сука.
    0xFFFFFFFF bitmap @ ! 0xFFFFFFFF bitmap @ 4 + !
    start_user_space @ free_pg_addr !
    free_pg_addr @ pgsz @ / free_pg_num !
;
