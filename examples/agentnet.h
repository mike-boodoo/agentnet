/* agentnet.h - the WebAssembly agent ABI, for C with no libc and no imports.
 *
 * Build:  clang --target=wasm32 -O2 -nostdlib -Wl,--no-entry -o my.wasm my.c
 *
 * The node writes JSON {"ctx":{...},"request":{...},"state":...} (keys sorted) into memory from an_alloc,
 * calls an_handle(ptr, len), and reads back JSON {"state":...,"reply":...}. A fresh instance runs every
 * call, so the static heap below starts empty each time. Any language that can export these three
 * symbols (memory, an_alloc, an_handle) and import nothing works the same way.
 */
#define AN_EXPORT(name) __attribute__((export_name(#name)))

static unsigned char an_heap[1 << 20];
static unsigned int an_top = 0;

AN_EXPORT(an_alloc) unsigned char *an_alloc(unsigned int n) {
  unsigned char *p = an_heap + an_top;
  an_top += (n + 7) & ~7u;
  return p;
}

static int an_strlen(const char *s) { int n = 0; while (s[n]) n++; return n; }

/* Position just after `"key":` at or after `from`, or -1. */
static int an_find(const unsigned char *b, int len, int from, const char *key) {
  if (from < 0) return -1;
  int k = an_strlen(key);
  for (int i = from; i + k + 3 <= len; i++) {
    if (b[i] != '"') continue;
    int j = 0;
    while (j < k && b[i + 1 + j] == key[j]) j++;
    if (j == k && b[i + 1 + k] == '"' && b[i + 2 + k] == ':') return i + 3 + k;
  }
  return -1;
}

static long long an_int_at(const unsigned char *b, int len, int i, long long dflt) {
  if (i < 0) return dflt;
  while (i < len && b[i] == ' ') i++;
  int neg = 0;
  if (i < len && b[i] == '-') { neg = 1; i++; }
  if (i >= len || b[i] < '0' || b[i] > '9') return dflt;
  long long v = 0;
  while (i < len && b[i] >= '0' && b[i] <= '9') v = v * 10 + (b[i++] - '0');
  return neg ? -v : v;
}

typedef struct { unsigned char *p; int n; } an_out;

static an_out an_begin(unsigned int cap) { an_out o; o.p = an_alloc(cap); o.n = 0; return o; }
static void an_puts(an_out *o, const char *s) { while (*s) o->p[o->n++] = (unsigned char)*s++; }
static void an_putint(an_out *o, long long v) {
  char t[24]; int n = 0;
  if (v < 0) { o->p[o->n++] = '-'; v = -v; }
  do { t[n++] = (char)('0' + v % 10); v /= 10; } while (v);
  while (n) o->p[o->n++] = (unsigned char)t[--n];
}
static long long an_done(an_out o) {
  return (long long)(((unsigned long long)(unsigned int)o.p << 32) | (unsigned int)o.n);
}
