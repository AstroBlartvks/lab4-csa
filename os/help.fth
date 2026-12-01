#include "io.fth"

\\print(" ".join("0x" + "".join(f"{b:02X}" for b in a.encode("utf-8"))[i:i+8] for i in range(0, len(a.encode("utf-8"))*2, 8)))
\\static_string intro "Forth OS. Вот справка:"
#define intro_1 0x466F7274 
#define intro_2 0x68204F53 
#define intro_3 0x2E20D092 
#define intro_4 0xD0BED182 
#define intro_5 0x20D181D0 
#define intro_6 0xBFD180D0 
#define intro_7 0xB0D0B2D0 
#define intro_8 0xBAD0B03A 
#define intro_9 0x20000000

static_string cmd_help "help - вывод справки"
static_string cmd_calc "calc - простой калькулятор"
static_string cmd_quit "quit - выйти"

: main 
    intro_1 io.print_packed intro_2 io.print_packed intro_3 io.print_packed 
    intro_4 io.print_packed intro_5 io.print_packed intro_6 io.print_packed 
    intro_7 io.print_packed intro_8 io.print_packed intro_9 io.print_packed cr

    cmd_help @ io.print_string cr
    cmd_calc @ io.print_string cr
    cmd_quit @ io.print_string cr
;