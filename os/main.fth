#include "strio.fth"
#include "io.fth"
#include "utils.fth"
#include "mkfs.fth"
#include "pgmem.fth"

#include "calc.fth"
#include "help.fth"

\\ os alloc
variable system_work
variable user_command_ptr 63 allot
static_string command_input ">> "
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

\\page memory
pgmem.init

\\ os start
begin
    command_input @ io.print_string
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
