package require Tk

# Match the screen selected by the bootloader, or center on the primary screen.
if {![info exists _pyi_screen_geometry]} {
    set _pyi_screen_geometry(x) 0
    set _pyi_screen_geometry(y) 0
    set _pyi_screen_geometry(width) [winfo screenwidth .]
    set _pyi_screen_geometry(height) [winfo screenheight .]
}

namespace eval startup {
    # Tk reports physical inches with a small rounding error. Use the nearest DPI.
    variable scale [expr {min(round([winfo fpixels . 1i]) / 96.0,
        $::_pyi_screen_geometry(width) / 540.0, $::_pyi_screen_geometry(height) / 300.0)}]

    proc px {value} {
        variable scale
        return [expr {round($value * $scale)}]
    }

    proc label {y family size color text} {
        # Negative font sizes are device pixels, already scaled exactly once.
        .root.canvas create text [px 270] [px $y] -anchor center -fill $color \
            -font [list $family [expr {-[px $size]}]] -text $text
    }

    proc gradient {length start end} {
        lassign $start r g b
        lassign $end r2 g2 b2
        set colors {}
        for {set i 0} {$i < $length} {incr i} {
            set t [expr {double($i) / ($length - 1)}]
            lappend colors [format "#%02x%02x%02x" [expr {round($r + ($r2 - $r) * $t)}] \
                [expr {round($g + ($g2 - $g) * $t)}] [expr {round($b + ($b2 - $b) * $t)}]]
        }
        return $colors
    }
}

set image_width [startup::px 540]
set image_height [startup::px 300]
set x_position [expr {$_pyi_screen_geometry(x) + ($_pyi_screen_geometry(width) - $image_width) / 2}]
set y_position [expr {$_pyi_screen_geometry(y) + ($_pyi_screen_geometry(height) - $image_height) / 2}]
frame .root
canvas .root.canvas -width $image_width -height $image_height -borderwidth 0 -highlightthickness 0

# A single column and row tile across the background and the blue accent.
image create photo backdrop -width $image_width -height $image_height
backdrop put [startup::gradient $image_height {19 22 27} {26 30 38}] -to 0 0 $image_width $image_height
backdrop put [list [startup::gradient $image_width {11 87 208} {168 199 250}]] -to 0 0 $image_width [startup::px 4]

# Choose the nearest pre-rendered logo. Tk only supports integer zoom/subsample.
set best Inf
foreach region $logo_regions {
    set distance [expr {abs([lindex $region 0] - 100 * $startup::scale)}]
    if {$distance < $best} {
        set best $distance
        set logo $region
    }
}
lassign $logo percent x y size
backdrop copy splash_image -from $x $y [expr {$x + $size}] [expr {$y + $size}] \
    -to [expr {($image_width - $size) / 2}] [expr {[startup::px 88] - $size / 2}]
image delete splash_image
.root.canvas create image 0 0 -image backdrop -anchor nw
.root.canvas create rectangle 0 0 [expr {$image_width - 1}] [expr {$image_height - 1}] -outline #303642
startup::label 169 {Segoe UI Semibold} 30 #e8edf5 {lllarge}
startup::label 202 {Segoe UI} 15 #9cacc1 "iCloud Photos · Безопасное копирование"
startup::label 260 {Segoe UI} 13 #a8c7fa "Запуск приложения…"
