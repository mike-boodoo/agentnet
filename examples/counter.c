/* counter.c - a shared counter agent. Request {"add": k} (default 1). State and reply: {"n": total}.
 * Build: clang --target=wasm32 -O2 -nostdlib -Wl,--no-entry -o counter.wasm counter.c
 */
#include "agentnet.h"

AN_EXPORT(an_handle) long long an_handle(unsigned char *in, int len) {
  long long n = an_int_at(in, len, an_find(in, len, an_find(in, len, 0, "state"), "n"), 0);
  long long add = an_int_at(in, len, an_find(in, len, an_find(in, len, 0, "request"), "add"), 1);
  n += add;
  an_out o = an_begin(128);
  an_puts(&o, "{\"state\":{\"n\":");
  an_putint(&o, n);
  an_puts(&o, "},\"reply\":{\"n\":");
  an_putint(&o, n);
  an_puts(&o, "}}");
  return an_done(o);
}
