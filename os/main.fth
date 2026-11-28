#include "strio.fth"
#include "io.fth"
#include "utils.fth"

\\ os alloc
variable system_work
variable user_command_ptr 63 allot
static_string command_quit "quit"

\\os init
utils._init_p10
1 system_work !


\\ os start
begin
    system_work @ if 0xFFFFFFF1 @ else 0 then
while
    user_command_ptr io.read_line

    user_command_ptr command_quit @ strio.strcmp
    0= if
        0 system_work !
    else
        user_command_ptr io.print_string cr
        \user_command_ptr utils.len . cr
        \user_command_ptr utils.fast_atoi32 ." status: " . ." ; number: " . cr
        \user_command_ptr utils.safe_atoi32 ." status: " . ." ; number: " . cr
    then
repeat
