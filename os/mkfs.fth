#include "strio.fth"

#define disk-addr 0xFFFFFFF3
#define disk-data 0xFFFFFFF4

variable current_inode

: read_word ( addr -- word )
    disk-addr ! disk-data @
;

: init 

    0 disk-addr !
    disk-data @

    0x4C465331 <> if
        ." Ошибка создания файловой системы. Сигнатура LFS1 не действительна" cr 1 exit
    else
        ." Сигантура LFS1 успешно найдена" cr
    then

    4 disk-addr !
    disk-data @ ." Версия: " . cr

    8 disk-addr !
    disk-data @ ." Inode корня: " . cr

    1 current_inode !
    0
;