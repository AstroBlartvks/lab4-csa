#include "io.fth"
#include "utils.fth"

variable _cmd_num
variable user_input 63 allot
static_string incorrect_cmd "Некорректная команда: "
static_string incorrect_num "Некорректное число!"
static_string result_num "Ваш результат: "
static_string welcome_string "Введите команду: add, sub, mul, div: "
static_string plz_write_a "Введите число a: "
static_string plz_write_b "Введите число b: "
static_string _add "add"
static_string _sub "sub"
static_string _mul "mul"
static_string _div "div"

: main 
    -1 _cmd_num !
    welcome_string @ io.print_string
    user_input io.read_line 

    user_input _add @ strio.strcmp
    0= if 0 _cmd_num ! then

    user_input _sub @ strio.strcmp
    0= if 1 _cmd_num ! then

    user_input _mul @ strio.strcmp
    0= if 2 _cmd_num ! then

    user_input _div @ strio.strcmp
    0= if 3 _cmd_num ! then


    _cmd_num @ -1 = if incorrect_cmd @ io.print_string user_input io.print_string cr exit then

    plz_write_a @ io.print_string
    user_input io.read_line
    user_input utils.safe_atoi32 
    0 <> if incorrect_num @ io.print_string cr drop exit then

    plz_write_b @ io.print_string
    user_input io.read_line
    user_input utils.safe_atoi32 
    0 <> if incorrect_num @ io.print_string cr drop exit then


    result_num @ io.print_string
    _cmd_num @
    0 = if + . cr exit then
    _cmd_num @ 
    1 = if - . cr exit then
    _cmd_num @
    2 = if * . cr exit then
    _cmd_num @
    3 = if / . cr exit then
;