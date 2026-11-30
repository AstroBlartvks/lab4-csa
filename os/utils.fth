#define disk-addr 0xFFFFFFF3
#define disk-data 0xFFFFFFF4

variable _inited_power10

: len (addr -- n)
\ возвращает длину строки, на которую указывает addr
    0
    begin 
        over over cells + @ 0 <>
    while
        1 +
    repeat
    swap
    drop
;


variable temp_pN_arr 40 allot
: _init_p10 ()
\ инициализация переменных для safe_atoi32
    0X1 temp_pN_arr !
    0XA temp_pN_arr 1 cells + !
    0X64 temp_pN_arr 2 cells + !
    0X3E8 temp_pN_arr 3 cells + !
    0X2710 temp_pN_arr 4 cells + !
    0X186A0 temp_pN_arr 5 cells + !
    0XF4240 temp_pN_arr 6 cells + !
    0X989680 temp_pN_arr 7 cells + !
    0X5F5E100 temp_pN_arr 8 cells + !
    0X3B9ACA00 temp_pN_arr 9 cells + !
    1 _inited_power10 !

    0 disk-addr !
    1337 disk-data !
    disk-data @ 
    1337 <> if
        ." Ошибка инициализации: не удалось записать в диск" cr
    else
        ." Инициализация прошла успешно" cr
    then


variable _result_safe_atoi32
variable _sign_atoi32
variable _temp_i_safe_atoi32
: safe_atoi32 (addr -- n status)
\ переводит str в int32, −2147483648 <= int32 <= 2147483647
\ status = 0, если успешно, status = -1, если ошибка
    _inited_power10 @ 0= if _init_p10 then

    dup len
    
    dup 0= if drop drop 0 -1 exit then

    dup 11 > if drop drop 0 -2 exit then
    dup 11 = if over @ 0x2D <> if drop drop 0 -2 exit then then \\ если есть минус
    
    over @ 0x2D = if -1 else 1 then _sign_atoi32 ! \\ если есть минус
    _sign_atoi32 @ -1 = if swap cell+ swap 1 - then

    ( addr len )
    1 -
    0 _temp_i_safe_atoi32 !
    0 _result_safe_atoi32 !

    begin 
        dup 0 >=
    while
        over _temp_i_safe_atoi32 @ cells + @ 0x30 - 0 < if cr drop drop 0 -3 exit then 
        over _temp_i_safe_atoi32 @ cells + @ 0x39 - 0 > if cr drop drop 0 -3 exit then
        over _temp_i_safe_atoi32 @ cells + @ 0x30 - ( addr len n_i{0->len-1} )
        over cells temp_pN_arr + @ * _result_safe_atoi32 @ + _result_safe_atoi32 !
        1 -
        _temp_i_safe_atoi32 @ 1 + _temp_i_safe_atoi32 !
    repeat
    drop drop
    _result_safe_atoi32 @ _sign_atoi32 @ * 0
;


: fast_atoi32 ( addr -- n )
\ переводит str в int32, −2147483648 <= int32 <= 2147483647
    dup @ 0x2D = if -1 else 1 then _sign_atoi32 ! \\ если есть минус
    _sign_atoi32 @ -1 = if cell+ then
    0
    ( addr, 0 )
    
    begin 
        over @ 0 <>
    while
        over @ 0x30 - swap 10 * +
        swap cell+ swap 
    repeat
    swap drop
    _sign_atoi32 @ *
;
