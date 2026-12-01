variable str_index
variable str_addr1
variable str_addr2

: strcmp ( addr1 addr2 -- a )
\ принимает адреса двух строк и сравнивает их. Если строки равны, возвращает 0, если не равны, то 1
  0 str_index !
  str_addr2 !
  str_addr1 !
  begin
    str_addr1 @ str_index @ cells + @ 0 <>
  while
    str_addr1 @ str_index @ cells + @
    str_addr2 @ str_index @ cells + @
    dup 0= if
      2drop 1 exit
    then
    <> if
      1 exit
    then

    str_index @ 1 + str_index !
  repeat

  str_addr2 @ str_index @ cells + @ 0 <> if
    1 exit
  then
  0
;

: create_string ( addr -- )

; 