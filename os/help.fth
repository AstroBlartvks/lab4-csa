#include "io.fth"

static_string intro "Forth OS. Вот справка:"
static_string cmd_help "help - вывод справки"
static_string cmd_calc "calc - простой калькулятор"
static_string cmd_quit "quit - выйти"

: main 
    intro @ io.print_string cr
    cmd_help @ io.print_string cr
    cmd_calc @ io.print_string cr
    cmd_quit @ io.print_string cr
;