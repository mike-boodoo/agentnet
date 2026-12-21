/* spin.c - burns compute on purpose, to show fuel metering: the caller pays, and a runaway call stops.
 * Request {"loops": k}. Reply {"done": k}.
 */
#include "agentnet.h"

AN_EXPORT(an_handle) long long an_handle(unsigned char *in, int len) {
  long long k = an_int_at(in, len, an_find(in, len, an_find(in, len, 0, "request"), "loops"), 1000);
  volatile long long acc = 0;
  for (long long i = 0; i < k; i++) acc += i;
  an_out o = an_begin(96);
  an_puts(&o, "{\"state\":null,\"reply\":{\"done\":");
  an_putint(&o, k);
  an_puts(&o, "}}");
  return an_done(o);
}
