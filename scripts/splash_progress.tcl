# Cover the decorative stripe in the 540 x 300 splash artwork before its first paint.
.root.canvas create line 143 235 397 235 -width 8 -capstyle round -fill #2c3544
.root.canvas create line 143 235 143 235 -width 8 -capstyle round -fill #518fff -tags bootFill

namespace eval startup {
    variable started [clock milliseconds]
    variable fraction 0.0
    variable finishing 0

    proc finish {name index operation} {
        variable finishing
        if {$finishing || $::status_text ne "lllarge-ready"} {return}
        # PyInstaller's _ipc_caller sets status_text on the existing IPC channel.
        upvar 1 channel client
        variable reply $client
        variable fraction
        variable from $fraction
        variable finishTime [clock milliseconds]
        variable duration [expr {180.0 + 300.0 * (1.0 - $from)}]
        set finishing 1
    }

    proc tick {} {
        variable started
        variable fraction
        variable finishing
        set now [clock milliseconds]
        if {!$finishing} {
            # An estimate during unpacking. Only the application's ready signal can finish it.
            set next [expr {0.95 * (1.0 - exp(-max(0, $now - $started) / 2250.0))}]
        } else {
            variable from
            variable finishTime
            variable duration
            set t [expr {min(1.0, max(0.0, ($now - $finishTime) / $duration))}]
            set next [expr {$from + (1.0 - $from) * $t * $t * (3.0 - 2.0 * $t)}]
        }
        set fraction [expr {max($fraction, $next)}]
        .root.canvas coords bootFill 143 235 [expr {143 + 254 * $fraction}] 235
        if {$finishing && $t >= 1.0} {
            variable reply
            update idletasks
            # Leave a full bar on screen briefly, then let Python reveal the window.
            after 120 [list startup::acknowledge $reply]
        } else {
            after 16 startup::tick
        }
    }

    proc acknowledge {client} {
        catch {puts -nonewline $client "1"; flush $client}
    }
}
trace add variable ::status_text write startup::finish
startup::tick
