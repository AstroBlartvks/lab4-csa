variable input-line-addr 
variable print-line-addr 
variable print-line-index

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