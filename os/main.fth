#include "strio.fth"
#include "io.fth"
#include "utils.fth"
#include "mkfs.fth"

#include "calc.fth"
#include "help.fth"

#include "vm.fth"
#include "syscall.fth"

vm.init
syscall.init

\\ os alloc
variable system_work
variable user_command_ptr 63 allot


#define cmd_input_please 0x3E3E2000 \\ ">> " 

static_string command_quit "quit"
static_string command_help "help"
static_string command_calc "calc"

\\os init
utils._init_p10
1 system_work !
drop

\\file system
mkfs.init
1 = if 0 system_work ! then
drop

\ 12 0x168 vm.load_program 0= if
\     0 enter_user
\ then

\\ os start
begin
    cmd_input_please io.print_packed
    system_work @ if 0xFFFFFFF1 @ else 0 then
while
    user_command_ptr io.read_line

    user_command_ptr command_quit @ strio.strcmp
    0= if 0 system_work ! then

    user_command_ptr command_calc @ strio.strcmp
    0= if calc.main then

    user_command_ptr command_help @ strio.strcmp
    0= if help.main then 
repeat
