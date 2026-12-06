variable input-line-addr 
variable print-line-addr 
variable print-line-index
variable utf8_value  
variable utf8_left 

: read_line ( addr -- )
\ принимает адрес внешнего input-line и заполянет его. максимум input-line 63 символа.
  dup input-line-addr !
  begin
    0xFFFFFFF1 @ if key else 10 then
    dup 10 <>
  while
    over input-line-addr @ 63 cells + < if
      over ! cell+
    else
      drop
    then
  repeat
  drop 0 swap !
;

: print_string ( addr -- )
  \ принимает адрес внешнего print-line и выводит его
  begin
    dup @
  while
    dup @ emit
    cell+
  repeat
  drop
;

: utf8_reset ( -- )
  0 utf8_left !
;

: utf8_emit ( byte -- )
  utf8_left @ 0= if
    dup 0x80 < if
      emit \ascii
    else
      dup 0xE0 < if
        0x1F and 1               
      else
        dup 0xF0 < if
          0x0F and 2             
        else
          0x07 and 3             
        then
      then
      utf8_left !
      utf8_value !
    then
  else
    0x3F and utf8_value @ 6 << or utf8_value !
    utf8_left @ 1 - dup utf8_left !
    0= if utf8_value @ emit then
  then
;


: print_char ( value -- )
  emit
;

: unpack_byte ( word index -- byte )
    8 * >> 0xFF and
;

: print_packed ( word -- )
  3
  begin
    dup 0 >=
  while
    over over unpack_byte
    dup 0 <> if utf8_emit else drop then
    1 -
  repeat
  drop drop
;