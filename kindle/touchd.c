/*
 * touchd - tiny gesture reader for jailbroken Kindles.
 * Finds the touchscreen in /dev/input, and prints one line per gesture,
 * with coordinates normalised to 0..1 (portrait, as the panel reports them):
 *     tap X Y
 *     dtap X Y
 *     swipe X0 Y0 X1 Y1
 *     lpress X Y        (held ~3 s without moving)
 * Each line ends with the time (Unix seconds) the gesture happened.
 * Build: arm-linux-gnueabi-gcc -static -O2 -o touchd touchd.c
 */
#include <fcntl.h>
#include <linux/input.h>
#include <math.h>
#include <poll.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>

#define BITS_LONG (sizeof(long) * 8)
#define TEST_BIT(b, a) (((a)[(b) / BITS_LONG] >> ((b) % BITS_LONG)) & 1)

static long now_ms(void) {
    struct timeval tv;
    gettimeofday(&tv, NULL);
    return tv.tv_sec * 1000L + tv.tv_usec / 1000;
}

int main(int argc, char **argv) {
    int fd = -1, ax = ABS_X, ay = ABS_Y;
    struct input_absinfo ix, iy;
    char path[64];
    for (int i = 0; i < 16 && fd < 0; i++) {
        snprintf(path, sizeof path, "/dev/input/event%d", i);
        if (argc > 1 && strcmp(argv[1], path) != 0) continue;
        int f = open(path, O_RDONLY);
        if (f < 0) continue;
        unsigned long abs[(ABS_MAX + BITS_LONG) / BITS_LONG] = {0};
        ioctl(f, EVIOCGBIT(EV_ABS, sizeof abs), abs);
        if (TEST_BIT(ABS_MT_POSITION_X, abs)) { ax = ABS_MT_POSITION_X; ay = ABS_MT_POSITION_Y; }
        else if (TEST_BIT(ABS_X, abs)) { ax = ABS_X; ay = ABS_Y; }
        else { close(f); continue; }
        ioctl(f, EVIOCGABS(ax), &ix);
        ioctl(f, EVIOCGABS(ay), &iy);
        if (ix.maximum <= ix.minimum || iy.maximum <= iy.minimum) { close(f); continue; }
        fd = f;
    }
    if (fd < 0) { fprintf(stderr, "touchd: no touchscreen found\n"); return 1; }
    fprintf(stderr, "touchd: using %s\n", path);
    setvbuf(stdout, NULL, _IOLBF, 0);

    int x = 0, y = 0, down = 0, was_down = 0;
    double sx = 0, sy = 0;
    long st = 0, pend_t = 0;
    double px = 0, py = 0;
    int pending = 0, lp_sent = 0;
    double cx = 0, cy = 0;
    struct input_event ev;
    struct pollfd pfd = { fd, POLLIN, 0 };

    for (;;) {
        int r = poll(&pfd, 1, (pending || (was_down && !lp_sent)) ? 50 : -1);
        if (pending && now_ms() - pend_t > 400) {
            printf("tap %.3f %.3f %ld\n", px, py, (long)time(NULL));
            pending = 0;
        }
        if (was_down && !lp_sent && now_ms() - st > 3000 && hypot(cx - sx, cy - sy) < 0.04) {
            printf("lpress %.3f %.3f %ld\n", sx, sy, (long)time(NULL));
            lp_sent = 1;
            pending = 0;
        }
        if (r <= 0) continue;
        if (read(fd, &ev, sizeof ev) != sizeof ev) continue;
        if (ev.type == EV_ABS) {
            if (ev.code == ax) x = ev.value;
            else if (ev.code == ay) y = ev.value;
            else if (ev.code == ABS_MT_TRACKING_ID) down = ev.value >= 0;
        } else if (ev.type == EV_KEY && ev.code == BTN_TOUCH) {
            down = ev.value != 0;
        } else if (ev.type == EV_SYN && ev.code == SYN_REPORT) {
            double nx = (double)(x - ix.minimum) / (ix.maximum - ix.minimum);
            double ny = (double)(y - iy.minimum) / (iy.maximum - iy.minimum);
            cx = nx; cy = ny;
            if (down && !was_down) { sx = nx; sy = ny; st = now_ms(); lp_sent = 0; }
            if (!down && was_down && lp_sent) { was_down = down; continue; }
            if (!down && was_down) {
                double d = hypot(nx - sx, ny - sy);
                long dur = now_ms() - st;
                if (d > 0.12 && dur < 1500) {
                    printf("swipe %.3f %.3f %.3f %.3f %ld\n", sx, sy, nx, ny, (long)time(NULL));
                    pending = 0;
                } else if (d < 0.05 && dur < 600) {
                    if (pending && now_ms() - pend_t < 400 && hypot(sx - px, sy - py) < 0.08) {
                        printf("dtap %.3f %.3f %ld\n", sx, sy, (long)time(NULL));
                        pending = 0;
                    } else {
                        pending = 1; pend_t = now_ms(); px = sx; py = sy;
                    }
                }
            }
            was_down = down;
        }
    }
}
