// Moteur de recherche de parcours en forme de dessin (voir app/gpsart.py).
//
// Une « pose » place le dessin sur la carte (taille, rotation, point du dessin posé sur le
// départ, légère déformation). Pour chaque pose, un Dijkstra sur (carrefour, avancement le long
// du dessin) trouve le chemin réel qui le suit au plus près. On balaie un millier de poses, puis
// on affine les meilleures.
#include <algorithm>
#include <array>
#include <atomic>
#include <cmath>
#include <cstdint>
#include <map>
#include <queue>
#include <random>
#include <thread>
#include <vector>

namespace {
struct Edge { int to; float len, weight, liked; };
// anchor : point du dessin posé sur le départ (boucle) ; pour un aller simple, 0 ou 1 = sens du tracé.
// dx, dy : décalage du dessin par rapport au départ (aller simple)
struct Pose { float perimeter, rotation, anchor, aspect, shear, dx = 0, dy = 0; };
struct Route { Pose pose; float cost = 1e9f, length = 0, rms = 0, liked = 0; std::vector<int> path; };
typedef std::pair<float, int64_t> Item;
const int64_t MAX_STEPS = 4096;

// Table de hachage réutilisée d'une pose à l'autre : la vider se réduit à changer d'époque
struct Table {
  static const int BITS = 20, SIZE = 1 << BITS;
  std::vector<int> epoch; std::vector<int64_t> key, parent; std::vector<float> dist; int now = 0, used = 0;
  Table() : epoch(SIZE, 0), key(SIZE), parent(SIZE), dist(SIZE) {}
  size_t slot(int64_t k) const {
    size_t h = (static_cast<uint64_t>(k) * 0x9E3779B97F4A7C15ull) >> (64 - BITS);
    while (epoch[h] == now && key[h] != k) h = (h + 1) & (SIZE - 1);
    return h;
  }
};

struct Search {
  int n; const float *X, *Y;
  std::vector<int> off; std::vector<Edge> edges;
  std::vector<std::pair<double, double>> drawing;
  int start; float target; bool closed; float retraced;  // part du dessin où l'on repasse sur ses pas

  void place(const Pose &p, std::vector<float> &px, std::vector<float> &py) const {
    int q = drawing.size();
    std::vector<double> x(q), y(q), c(q + 1, 0.0);
    double co = cos(p.rotation), si = sin(p.rotation);
    for (int i = 0; i < q; i++) {
      double u = drawing[i].first * p.aspect + p.shear * drawing[i].second, v = drawing[i].second / p.aspect;
      x[i] = u * co - v * si; y[i] = u * si + v * co;
    }
    const int sides = closed ? q : q - 1;
    for (int i = 0; i < sides; i++) { int j = (i + 1) % q; c[i + 1] = c[i] + hypot(x[j] - x[i], y[j] - y[i]); }
    double scale = p.perimeter / c[sides];
    int K = std::min<int>(std::lround(p.perimeter / step()), MAX_STEPS - 1);
    px.resize(K + 1); py.resize(K + 1);
    for (int k = 0; k <= K; k++) {
      double at = (double)k / K, a = (closed ? fmod(p.anchor + at, 1.0) : p.anchor > .5f ? 1 - at : at) * c[sides];
      int i = std::min<int>(std::max<int>(std::upper_bound(c.begin(), c.begin() + sides + 1, a) - c.begin() - 1, 0), sides - 1), j = (i + 1) % q;
      double f = (a - c[i]) / std::max(1e-9, c[i + 1] - c[i]);
      px[k] = scale * (x[i] + f * (x[j] - x[i])); py[k] = scale * (y[i] + f * (y[j] - y[i]));
    }
    double ox = px[0], oy = py[0];
    for (int k = 0; k <= K; k++) { px[k] += X[start] - ox + p.dx; py[k] += Y[start] - oy + p.dy; }
  }
  float step() const { return std::min(20.f, std::max(6.f, target / 650)); }

  Route solve(const Pose &pose, Table &t) const {
    Route r; r.pose = pose;
    std::vector<float> px, py; place(pose, px, py);
    const int K = px.size() - 1; const float ds = step();
    // un grand dessin tolère de plus grands écarts qu'un petit
    const float size = std::min(1.6f, std::max(0.6f, std::sqrt(target / 10000)));
    const float sigma2 = 900 * size * size, reach2 = 19600 * size * size;
    const int closing = std::max<int>(3, std::lround(200 * size / ds));
    t.now++; t.used = 0;
    std::priority_queue<Item, std::vector<Item>, std::greater<Item>> queue;
    auto put = [&](int64_t k, float d, int64_t from) {
      size_t h = t.slot(k);
      if (t.epoch[h] != t.now) {
        if (t.used > Table::SIZE * 7 / 10) return;
        t.used++; t.epoch[h] = t.now; t.key[h] = k;
      } else if (d >= t.dist[h] - 1e-4f) return;
      t.dist[h] = d; t.parent[h] = from; queue.push({d, k});
    };
    put(start * MAX_STEPS, 0, -1);
    int64_t last = -1;
    while (!queue.empty()) {
      Item it = queue.top(); queue.pop();
      float d = it.first; int64_t state = it.second;
      if (d > t.dist[t.slot(state)] + 1e-3f) continue;
      int u = state / MAX_STEPS, k = state % MAX_STEPS;
      if (k == K && (!closed || u == start)) { last = state; break; }
      for (int e = off[u]; e < off[u + 1]; e++) {
        const Edge &E = edges[e]; int v = E.to;
        // l'avancement ne recule jamais et ne va pas plus vite que le chemin parcouru
        int hi = std::min(K, k + (int)std::ceil(E.len / ds * 1.6f) + 1), at = k; float best = 1e18f;
        for (int j = k; j <= hi; j++) { float dx = X[v] - px[j], dy = Y[v] - py[j], q = dx * dx + dy * dy; if (q < best) { best = q; at = j; } }
        if (closed && v == start && k > K - closing) { best = 0; at = K; }
        if (best > reach2) continue;
        int b = std::min(at + 1, K), a = std::max(b - 2, 0);
        float tx = px[b] - px[a], ty = py[b] - py[a];
        float along = ((X[v] - X[u]) * tx + (Y[v] - Y[u]) * ty) / (E.len + .01f) / (std::hypot(tx, ty) + 1e-6f);
        put(v * MAX_STEPS + at, d + E.len * (E.weight * (1 + best / sigma2) + .7f * (1 - along)), state);
      }
    }
    if (last < 0) return r;
    for (int64_t s = last; s >= 0; s = t.parent[t.slot(s)]) r.path.push_back(s / MAX_STEPS);
    std::reverse(r.path.begin(), r.path.end());

    std::map<std::pair<int, int>, int> seen; double length = 0, liked = 0, twice = 0;
    std::vector<float> qx, qy;
    for (size_t i = 0; i + 1 < r.path.size(); i++) {
      int u = r.path[i], v = r.path[i + 1];
      for (int e = off[u]; e < off[u + 1]; e++) if (edges[e].to == v) {
        length += edges[e].len; liked += edges[e].len * edges[e].liked;
        if (seen[{std::min(u, v), std::max(u, v)}]++) twice += edges[e].len;
        break;
      }
      int c = std::max(1, (int)(std::hypot(X[u] - X[v], Y[u] - Y[v]) / (1.5f * ds)));
      for (int j = 0; j < c; j++) { qx.push_back(X[u] + (X[v] - X[u]) * j / c); qy.push_back(Y[u] + (Y[v] - Y[u]) * j / c); }
    }
    if (length <= 0) return r;
    // écart dans les deux sens : du parcours au dessin et du dessin au parcours
    double worst = 0;
    auto gap = [&](const std::vector<float> &ax, const std::vector<float> &ay, const std::vector<float> &bx, const std::vector<float> &by) {
      double sum = 0;
      for (size_t i = 0; i < ax.size(); i++) {
        float m = 1e18f;
        for (size_t j = 0; j < bx.size(); j++) { float dx = ax[i] - bx[j], dy = ay[i] - by[j]; m = std::min(m, dx * dx + dy * dy); }
        sum += m; worst = std::max(worst, (double)m);
      }
      return sum / ax.size();
    };
    double one = gap(qx, qy, px, py), two = gap(px, py, qx, qy);
    r.length = length; r.rms = std::sqrt((one + two) / 2); r.liked = liked / length;
    double off_target = std::max(0.0, std::fabs(length - target) / target - .02);
    r.cost = (r.rms + .25 * std::sqrt(worst)) * 1e4 / pose.perimeter + 400 * off_target + 150 * std::max(0.0, twice / length - retraced) + 25 * (1 - r.liked)
      + 40 * std::fabs(pose.rotation) + 60 * std::fabs(std::log(pose.aspect)) + 60 * std::fabs(pose.shear);
    return r;
  }
};

// ---------- boucle découverte ----------
//
// Réseau réduit à ses carrefours, sur lequel on relie des points de passage posés en rond. Une
// rue déjà courue « coûte » plus cher, une rue déjà prise dans la boucle bien plus encore.
struct Street { int a, b; float len, cost, fresh, liked; std::vector<float> z; std::vector<int> nodes; std::vector<std::pair<float, float>> samples; };
struct Link { int to, street; };
struct Loop { float score = -1e9f, length = 0, fresh = 0, twice = 0, climb = 0; std::vector<std::pair<int, bool>> streets; };
struct Stop { float first, second; int node = -1; };  // node : carrefour imposé par l'utilisateur, qui ne bouge pas
struct Plan { float bearing, radius; std::vector<Stop> at; };  // points de passage, en mètres

struct Walker {
  std::vector<float> dist; std::vector<int> epoch, from, used, trod; std::vector<float> when; int now = 0, lap = 0;
  Walker(int n, int m, size_t ground) : dist(n), epoch(n, 0), from(n), used(m, 0), trod(ground, 0), when(ground) {}
};

struct Discovery {
  std::vector<float> X, Y; std::vector<int> off; std::vector<Link> links; std::vector<Street> streets;
  int start = -1; float target = 0, cheapest = 1, wanted = 0;  // wanted : dénivelé positif voulu, 0 = peu importe
  std::vector<std::vector<int>> cells; float x0 = 0, y0 = 0; int cols = 0, rows = 0;
  static constexpr float CELL = 150;
  static constexpr float STEP = 32;  // maille du sol foulé : deux trottoirs d'une même rue y sont voisins
  int wide = 0, high = 0;

  void build(int n, const float *px, const float *py, int m, const int *A, const int *B, const float *len, const float *weight,
             const float *fresh, const float *liked, const float *Z, int s0, std::vector<int> &via) {
    std::vector<int> deg(n, 0), at(n + 1, 0);
    for (int i = 0; i < m; i++) { deg[A[i]]++; deg[B[i]]++; }
    for (int i = 0; i < n; i++) at[i + 1] = at[i] + deg[i];
    std::vector<Link> raw(2 * (size_t)m); { std::vector<int> k(at); for (int i = 0; i < m; i++) { raw[k[A[i]]++] = {B[i], i}; raw[k[B[i]]++] = {A[i], i}; } }
    auto kept = [&](int v) { return v == s0 || deg[v] != 2 || std::find(via.begin(), via.end(), v) != via.end(); };
    std::vector<int> id(n, -1); std::vector<char> seen(m, 0);
    auto add = [&](int v) { if (id[v] < 0) { id[v] = X.size(); X.push_back(px[v]); Y.push_back(py[v]); } return id[v]; };
    for (int v = 0; v < n; v++) if (deg[v] && kept(v)) for (int e = at[v]; e < at[v + 1]; e++) {
      if (seen[raw[e].street]) continue;
      Street st = {add(v), -1, 0, 0, 0, 0, {Z[v]}, {v}, {}}; int u = v; Link l = raw[e];
      while (true) {
        int k = l.street; seen[k] = 1;
        st.len += len[k]; st.cost += len[k] * weight[k]; st.fresh += len[k] * fresh[k]; st.liked += len[k] * liked[k];
        u = l.to; st.nodes.push_back(u); st.z.push_back(Z[u]);
        if (kept(u)) break;
        l = raw[at[u]].street == k ? raw[at[u] + 1] : raw[at[u]];
      }
      st.b = add(u);
      if (st.a == st.b) continue;
      float next = STEP / 2, gone = 0;
      for (size_t i = 0; i + 1 < st.nodes.size(); i++) {
        int p = st.nodes[i], q = st.nodes[i + 1]; float d = std::hypot(px[p] - px[q], py[p] - py[q]);
        for (; next <= gone + d; next += STEP) { float f = (next - gone) / d; st.samples.push_back({px[p] + f * (px[q] - px[p]), py[p] + f * (py[q] - py[p])}); }
        gone += d;
      }
      if (st.samples.empty()) st.samples.push_back({(px[st.nodes.front()] + px[st.nodes.back()]) / 2, (py[st.nodes.front()] + py[st.nodes.back()]) / 2});
      streets.push_back(std::move(st));
    }
    start = id[s0];
    for (int &v : via) v = id[v];
    via.erase(std::remove(via.begin(), via.end(), -1), via.end());
    int N = X.size(); off.assign(N + 1, 0); links.resize(2 * streets.size());
    for (auto &st : streets) { off[st.a + 1]++; off[st.b + 1]++; if (st.len > 1) cheapest = std::min(cheapest, st.cost / st.len); }
    for (int i = 0; i < N; i++) off[i + 1] += off[i];
    { std::vector<int> k(off); for (int i = 0; i < (int)streets.size(); i++) { links[k[streets[i].a]++] = {streets[i].b, i}; links[k[streets[i].b]++] = {streets[i].a, i}; } }
    x0 = *std::min_element(X.begin(), X.end()); y0 = *std::min_element(Y.begin(), Y.end());
    cols = (*std::max_element(X.begin(), X.end()) - x0) / CELL + 1; rows = (*std::max_element(Y.begin(), Y.end()) - y0) / CELL + 1;
    cells.assign((size_t)cols * rows, {});
    wide = cols * CELL / STEP + 2; high = rows * CELL / STEP + 2;
    for (int i = 0; i < N; i++) if (off[i + 1] - off[i] > 1) cells[(int)((Y[i] - y0) / CELL) * (size_t)cols + (int)((X[i] - x0) / CELL)].push_back(i);
  }

  int nearest(float x, float y) const {
    int cx = (x - x0) / CELL, cy = (y - y0) / CELL, best = -1; float d = 1e18f;
    for (int r = 0; r < 8 && best < 0; r++)
      for (int j = cy - r - 1; j <= cy + r + 1; j++) for (int i = cx - r - 1; i <= cx + r + 1; i++) {
        if (i < 0 || j < 0 || i >= cols || j >= rows) continue;
        for (int v : cells[j * (size_t)cols + i]) { float q = std::hypot(X[v] - x, Y[v] - y); if (q < d) { d = q; best = v; } }
      }
    return best;
  }

  bool leg(int from, int to, Walker &w, std::vector<std::pair<int, bool>> &out) const {
    if (from == to) return true;
    std::priority_queue<std::pair<float, int>, std::vector<std::pair<float, int>>, std::greater<std::pair<float, int>>> queue;
    auto guess = [&](int v) { return cheapest * std::hypot(X[v] - X[to], Y[v] - Y[to]); };
    w.now++; w.epoch[from] = w.now; w.dist[from] = 0; w.from[from] = -1; queue.push({guess(from), from});
    while (!queue.empty()) {
      auto top = queue.top(); queue.pop(); int u = top.second;
      if (u == to) break;
      if (top.first > w.dist[u] + guess(u) + 1e-2f * (1 + w.dist[u] * 1e-3f)) continue;
      for (int e = off[u]; e < off[u + 1]; e++) {
        const Street &st = streets[links[e].street]; int v = links[e].to;
        float d = w.dist[u] + st.cost * (w.used[links[e].street] == w.lap ? 6.f : 1.f);
        if (w.epoch[v] != w.now || d < w.dist[v]) { w.epoch[v] = w.now; w.dist[v] = d; w.from[v] = links[e].street; queue.push({d + guess(v), v}); }
      }
    }
    if (w.epoch[to] != w.now) return false;
    size_t first = out.size();
    for (int v = to; v != from;) { const Street &st = streets[w.from[v]]; bool forward = st.b == v; out.push_back({w.from[v], forward}); v = forward ? st.a : st.b; }
    std::reverse(out.begin() + first, out.end());
    for (size_t i = first; i < out.size(); i++) w.used[out[i].first] = w.lap;
    return true;
  }

  Loop walk(const Plan &p, Walker &w) const {
    Loop r; w.lap++; int at = start; std::vector<std::pair<int, bool>> path; std::vector<size_t> reached;
    for (auto &q : p.at) { int v = q.node >= 0 ? q.node : nearest(q.first, q.second); if (v < 0 || !leg(at, v, w, path)) return r; at = v; if (q.node >= 0) reached.push_back(path.size()); }
    if (!leg(at, start, w, path)) return r;
    size_t floor = 0, next = 0;  // on retire les impasses, sauf celle qui mène à un point demandé
    for (size_t i = 0; i < path.size(); i++) {
      while (next < reached.size() && reached[next] == i) { floor = r.streets.size(); next++; }
      if (r.streets.size() > floor && r.streets.back().first == path[i].first) r.streets.pop_back(); else r.streets.push_back(path[i]);
    }
    if (r.streets.size() < 2) return Loop();
    float foot = 0, top = 0; bool begun = false;  // même règle que elevation.climb
    auto rise = [&](float h) {
      if (!begun) { foot = top = h; begun = true; }
      if (h > top) top = h;
      else if (h < top - 4) { r.climb += std::max(0.f, top - foot); foot = top = h; }
      if (h < foot) foot = top = h;
    };
    w.lap++; double liked = 0; int turns = 0; float px = 0, py = 0;
    for (auto &s : r.streets) {
      const Street &st = streets[s.first]; liked += st.liked;
      if (wanted > 0) for (size_t i = 0; i < st.z.size(); i++) rise(st.z[s.second ? i : st.z.size() - 1 - i]);
      // déjà passé ici, ou juste à côté, il y a un moment : ni nouveau, ni agréable
      int again = 0, count = st.samples.size();
      for (int i = 0; i < count; i++) {
        auto &q = st.samples[s.second ? i : count - 1 - i]; float along = r.length + st.len * (i + .5f) / count;
        int cx = std::min(wide - 1, std::max(0, (int)((q.first - x0) / STEP))), cy = std::min(high - 1, std::max(0, (int)((q.second - y0) / STEP)));
        bool back = false;
        for (int v = std::max(0, cy - 1); v <= std::min(high - 1, cy + 1) && !back; v++) for (int u = std::max(0, cx - 1); u <= std::min(wide - 1, cx + 1); u++) {
          size_t c = v * (size_t)wide + u; if (w.trod[c] == w.lap && along - w.when[c] > 200) { back = true; break; }
        }
        again += back; size_t c = cy * (size_t)wide + cx; if (w.trod[c] != w.lap) { w.trod[c] = w.lap; w.when[c] = along; }
      }
      float share = (float)again / count; r.length += st.len; r.twice += share * st.len; r.fresh += (1 - share) * st.fresh;
      int a = s.second ? st.a : st.b, b = s.second ? st.b : st.a; float dx = X[b] - X[a], dy = Y[b] - Y[a], d = std::hypot(dx, dy) + 1e-3f;
      if (px * dx / d + py * dy / d < .5f && (px || py)) turns++;
      px = dx / d; py = dy / d;
    }
    r.climb += std::max(0.f, top - foot);
    r.score = r.fresh / target - 1.2f * r.twice / r.length - 4 * std::max(0.f, std::fabs(r.length - target) / target - .015f)
      - .012f * turns / (r.length / 1000) + .15f * liked / r.length
      - (wanted > 0 ? 1.5f * std::min(4.f, std::max(0.f, std::fabs(r.climb - wanted) / std::max(wanted, .02f * target) - .05f)) : 0);
    return r;
  }
  // même boucle, agrandie ou réduite jusqu'à tomber sur la distance voulue
  Loop fit(Plan &p, Walker &w) const {
    Loop best = walk(p, w); Plan now = p; Loop last = best;
    for (int k = 0; k < 3 && last.length > 0 && std::fabs(last.length - target) > .04f * target; k++) {
      float f = std::min(1.5f, std::max(.6f, target / last.length));
      for (auto &q : now.at) if (q.node < 0) { q.first = X[start] + f * (q.first - X[start]); q.second = Y[start] + f * (q.second - Y[start]); }
      last = walk(now, w);
      if (last.score > best.score) { best = last; p = now; }
    }
    return best;
  }
};

bool better(const Route &a, const Route &b) { return a.cost < b.cost; }
}  // namespace

extern "C" {
// state : [fait, total, annulation demandée]. Rend le nombre de parcours trouvés (-1 : annulé).
int gpsart_search(int n, const float *X, const float *Y, int m, const int *A, const int *B, const float *len, const float *weight,
                  const float *liked, int q, const double *shape, int start, float target, int closed, float retraced, float max_rotation, int threads,
                  volatile int *state, int max_routes, int path_cap, float *metrics, int *path_len, int *paths, int shape_n, float *placed) {
  Search s; s.n = n; s.X = X; s.Y = Y; s.start = start; s.target = target; s.closed = closed; s.retraced = retraced;
  s.off.assign(n + 1, 0); s.edges.resize(2 * (size_t)m);
  for (int i = 0; i < m; i++) { s.off[A[i] + 1]++; s.off[B[i] + 1]++; }
  for (int i = 0; i < n; i++) s.off[i + 1] += s.off[i];
  { std::vector<int> at(s.off);
    for (int i = 0; i < m; i++) { s.edges[at[A[i]]++] = {B[i], len[i], weight[i], liked[i]}; s.edges[at[B[i]]++] = {A[i], len[i], weight[i], liked[i]}; } }
  for (int i = 0; i < q; i++) s.drawing.push_back({shape[2 * i], shape[2 * i + 1]});
  threads = std::max(1, threads);
  std::vector<Table> tables(threads);
  std::atomic<int> done(0);

  auto parallel = [&](int count, auto &&work) {
    std::atomic<int> next(0); std::vector<std::thread> pool;
    for (int w = 0; w < threads; w++) pool.emplace_back([&, w] { for (int i; !state[2] && (i = next++) < count;) work(i, tables[w]); });
    for (auto &t : pool) t.join();
  };
  auto tick = [&] { state[0] = ++done; };

  const int PROBES = 24, ANCHORS = 48, ROTATIONS = 7, SIZES = 3, KEEP = 8, REFINE = 160;
  state[1] = PROBES + ANCHORS * ROTATIONS * SIZES + KEEP * REFINE;
  // de combien les vrais chemins rallongent-ils le dessin ici ? La taille à essayer en dépend
  std::vector<Route> probes(PROBES);
  parallel(PROBES, [&](int i, Table &t) { probes[i] = s.solve({.82f * target, closed ? 0 : max_rotation * (i / 2 - 6) / 6, closed ? (float)i / PROBES : i % 2, 1, 0}, t); tick(); });
  std::vector<float> detours;
  for (auto &r : probes) if (r.length > 0) detours.push_back(r.length / r.pose.perimeter);
  std::sort(detours.begin(), detours.end());
  float fit = detours.empty() ? .8f : 1 / std::min(1.8f, std::max(1.f, detours[detours.size() / 2]));

  std::vector<Pose> poses;
  const float slack = std::min(200.f, target / 60);  // aller simple : le dessin peut commencer un peu à côté du départ
  for (float f : {.94f, 1.f, 1.06f}) for (int r = 0; r < ROTATIONS; r++) for (int a = 0; a < ANCHORS; a++) {
    Pose p = {f * fit * target, max_rotation * (r - ROTATIONS / 2) / (ROTATIONS / 2), (float)a / ANCHORS, 1, 0};
    if (!closed) {  // deux sens, 24 décalages en spirale
      int i = a / 2; float turn = 2.4f * i, far = slack * std::sqrt(i / 23.f);
      p.anchor = a % 2; p.dx = far * std::cos(turn); p.dy = far * std::sin(turn);
    }
    poses.push_back(p);
  }
  std::vector<Route> all(poses.size());
  parallel(poses.size(), [&](int i, Table &t) { all[i] = s.solve(poses[i], t); tick(); });
  std::sort(all.begin(), all.end(), better);

  std::vector<Route> best;  // assez différents les uns des autres pour laisser un vrai choix
  for (auto &r : all) {
    if (r.cost > 1e8f || (int)best.size() == KEEP) break;
    bool fresh = true;
    for (auto &b : best) { 
      if (closed) { float d = std::fabs(b.pose.anchor - r.pose.anchor); if (std::min(d, 1 - d) < .06f) fresh = false; }
      else if (b.pose.anchor == r.pose.anchor && std::fabs(b.pose.rotation - r.pose.rotation) < .3f * max_rotation
               && std::hypot(b.pose.dx - r.pose.dx, b.pose.dy - r.pose.dy) < .5f * slack) fresh = false;
    }
    if (fresh) best.push_back(r);
  }
  parallel(best.size(), [&](int i, Table &t) {
    std::mt19937 gen(i + 1); std::normal_distribution<float> N; float s1 = 1;
    for (int k = 0; k < REFINE && !state[2]; k++) {
      Pose p = best[i].pose;
      p.perimeter *= 1 + .025f * s1 * N(gen);
      p.rotation = std::max(-max_rotation, std::min(max_rotation, p.rotation + .05f * s1 * N(gen)));
      if (closed) p.anchor = std::fmod(p.anchor + .008f * s1 * N(gen) + 1, 1.f);
      else { p.dx += .3f * slack * s1 * N(gen); p.dy += .3f * slack * s1 * N(gen); }
      p.aspect *= 1 + .03f * s1 * N(gen); p.shear += .02f * s1 * N(gen);
      Route r = s.solve(p, t);
      if (better(r, best[i])) best[i] = r;
      if (k % 40 == 39) s1 *= .6f;
      tick();
    }
  });
  if (state[2]) return -1;
  std::sort(best.begin(), best.end(), better);
  int out = 0;
  for (auto &r : best) {
    if (out == max_routes) break;
    if ((int)r.path.size() > path_cap) continue;
    float *f = metrics + 4 * out; f[0] = r.length; f[1] = r.rms; f[2] = r.liked; f[3] = r.cost;
    path_len[out] = r.path.size(); std::copy(r.path.begin(), r.path.end(), paths + (size_t)path_cap * out);
    std::vector<float> px, py; s.place(r.pose, px, py);
    for (int i = 0; i < shape_n; i++) { int k = (size_t)i * (px.size() - 1) / (shape_n - 1); placed[2 * (out * shape_n + i)] = px[k]; placed[2 * (out * shape_n + i) + 1] = py[k]; }
    out++;
  }
  state[0] = state[1];
  return out;
}

// Boucles passant par le plus de chemins nouveaux (fresh = 1). metrics : longueur, nouveau, dénivelé, note.
// Z : altitude des points ; climb : dénivelé voulu (0 = peu importe) ; via : points où passer.
int discovery_search(int n, const float *X, const float *Y, int m, const int *A, const int *B, const float *len, const float *weight,
                     const float *fresh, const float *liked, const float *Z, float climb, int vias, const int *via, int start, float target, int threads, volatile int *state,
                     int max_routes, int path_cap, float *metrics, int *path_len, int *paths) {
  Discovery g; g.target = target; g.wanted = climb; std::vector<int> fixed(via, via + vias);
  g.build(n, X, Y, m, A, B, len, weight, fresh, liked, Z, start, fixed);
  threads = std::max(1, threads);
  std::vector<Walker> walkers; for (int i = 0; i < threads; i++) walkers.emplace_back(g.X.size(), g.streets.size(), (size_t)g.wide * g.high);
  std::atomic<int> done(0);
  auto parallel = [&](int count, auto &&work) {
    std::atomic<int> next(0); std::vector<std::thread> pool;
    for (int w = 0; w < threads; w++) pool.emplace_back([&, w] { for (int i; !state[2] && (i = next++) < count;) work(i, walkers[w]); });
    for (auto &t : pool) t.join();
  };
  const int BEARINGS = 24, KEEP = 10, REFINE = 90; const float PI = 3.14159265f;
  std::vector<Plan> plans;
  for (int b = 0; b < BEARINGS; b++) for (int c = vias ? 0 : 2; c <= 5; c++) for (float flat : {1.f, .6f}) {
    Plan p; p.bearing = 2 * PI * b / BEARINGS; p.radius = target / (2 * PI * 1.35f);
    for (int i = 1; i <= c; i++) {  // sur une ellipse passant par le départ
      float t = PI + 2 * PI * i / (c + 1), u = p.radius * (1 + std::cos(t)), v = p.radius * flat * std::sin(t);
      p.at.push_back({g.X[g.start] + u * std::cos(p.bearing) - v * std::sin(p.bearing), g.Y[g.start] + u * std::sin(p.bearing) + v * std::cos(p.bearing)});
    }
    for (int v : fixed) {  // chacun là où il rallonge le moins le tour
      Stop s = {g.X[v], g.Y[v], v}, home = {g.X[g.start], g.Y[g.start]}; size_t where = 0; float least = 1e18f;
      for (size_t k = 0; k <= p.at.size(); k++) {
        const Stop &a = k ? p.at[k - 1] : home, &b = k < p.at.size() ? p.at[k] : home;
        float more = std::hypot(a.first - s.first, a.second - s.second) + std::hypot(b.first - s.first, b.second - s.second) - std::hypot(a.first - b.first, a.second - b.second);
        if (more < least) { least = more; where = k; }
      }
      p.at.insert(p.at.begin() + where, s);
    }
    plans.push_back(p);
  }
  state[1] = plans.size() + KEEP * REFINE;
  std::vector<Loop> loops(plans.size());
  parallel(plans.size(), [&](int i, Walker &w) { loops[i] = g.fit(plans[i], w); state[0] = ++done; });

  auto overlap = [&](const Loop &a, const Loop &b) {
    std::vector<char> in(g.streets.size(), 0); for (auto &s : b.streets) in[s.first] = 1;
    float both = 0; for (auto &s : a.streets) if (in[s.first]) both += g.streets[s.first].len;
    return both / std::max(1.f, a.length);
  };
  auto distinct = [&](std::vector<int> order, const std::vector<Loop> &from, int most, float limit) {
    std::sort(order.begin(), order.end(), [&](int a, int b) { return from[a].score > from[b].score; });
    std::vector<int> out;
    for (int i : order) {
      if ((int)out.size() == most || from[i].score < -1e8f) break;
      bool fresh_one = true; for (int j : out) if (overlap(from[i], from[j]) > limit) fresh_one = false;
      if (fresh_one) out.push_back(i);
    }
    return out;
  };
  auto all = [](size_t count) { std::vector<int> v(count); for (size_t i = 0; i < count; i++) v[i] = i; return v; };
  std::vector<int> chosen = distinct(all(loops.size()), loops, KEEP, .7f);
  std::vector<Plan> bp; std::vector<Loop> bl; for (int i : chosen) { bp.push_back(plans[i]); bl.push_back(loops[i]); }
  parallel(bl.size(), [&](int i, Walker &w) {
    std::mt19937 gen(i + 1); std::normal_distribution<float> N; std::uniform_real_distribution<float> U; float step = bp[i].radius * .5f;
    for (int k = 0; k < REFINE && !state[2]; k++) {
      Plan p = bp[i]; float what = U(gen); size_t j = std::min(p.at.size() - 1, (size_t)(U(gen) * p.at.size()));
      if (what < .15f && p.at.size() > 2) { if (p.at[j].node < 0) p.at.erase(p.at.begin() + j); }
      else if (what < .35f && p.at.size() < 8) {
        Stop a = j ? p.at[j - 1] : Stop{g.X[g.start], g.Y[g.start]}, b = p.at[j];
        p.at.insert(p.at.begin() + j, {(a.first + b.first) / 2 + step * N(gen), (a.second + b.second) / 2 + step * N(gen)});
      } else if (p.at[j].node < 0) { p.at[j].first += step * N(gen); p.at[j].second += step * N(gen); }
      Loop r = g.fit(p, w);
      if (r.score > bl[i].score) { bl[i] = r; bp[i] = p; }
      if (k % 30 == 29) step *= .6f;
      state[0] = ++done;
    }
  });
  if (state[2]) return -1;
  int out = 0;
  for (int i : distinct(all(bl.size()), bl, max_routes, .6f)) {
    std::vector<int> nodes = {start};
    for (auto &s : bl[i].streets) {
      const auto &v = g.streets[s.first].nodes;
      if (s.second) nodes.insert(nodes.end(), v.begin() + 1, v.end()); else nodes.insert(nodes.end(), v.rbegin() + 1, v.rend());
    }
    if ((int)nodes.size() > path_cap) continue;
    float *f = metrics + 4 * out; f[0] = bl[i].length; f[1] = bl[i].fresh; f[2] = bl[i].climb; f[3] = bl[i].score;
    path_len[out] = nodes.size(); std::copy(nodes.begin(), nodes.end(), paths + (size_t)path_cap * out); out++;
  }
  state[0] = state[1];
  return out;
}

// Carrefours d'un réseau dont on n'a que les traits (voir app/vectiles.py). Deux traits de même
// niveau qui se croisent ou se touchent se rejoignent ; un pont ou un tunnel (autre niveau) ne
// rejoint les autres que par ses bouts. seg : x1, y1, x2, y2. ends : 1 = début de ligne, 2 = fin.
// Rend le nombre d'arêtes, ou -1 si les tableaux de sortie sont trop petits.
int planarize(int n, const double *seg, const signed char *level, const unsigned char *ends, double tol,
              int max_nodes, double *nodes, int *node_count, int max_edges, int *edges, int *source) {
  const double CELL = 64;
  double x0 = 1e18, y0 = 1e18, x1 = -1e18, y1 = -1e18;
  for (int i = 0; i < n; i++) for (int k = 0; k < 4; k += 2) { x0 = std::min(x0, seg[4 * i + k]); x1 = std::max(x1, seg[4 * i + k]); y0 = std::min(y0, seg[4 * i + k + 1]); y1 = std::max(y1, seg[4 * i + k + 1]); }
  if (!n) { *node_count = 0; return 0; }
  const int cols = (x1 - x0) / CELL + 3, rows = (y1 - y0) / CELL + 3;
  auto cx = [&](double v) { return (int)((v - x0) / CELL) + 1; }; auto cy = [&](double v) { return (int)((v - y0) / CELL) + 1; };
  std::vector<std::vector<int>> grid((size_t)cols * rows);
  auto sweep = [&](int i, auto &&visit) {  // cases que le trait traverse, à tol près
    const double *s = seg + 4 * i;
    for (int r = cy(std::min(s[1], s[3]) - tol); r <= cy(std::max(s[1], s[3]) + tol); r++) {
      double top = y0 + (r - 1) * CELL - tol, low = top + CELL + 2 * tol, a = 0, b = 1, dy = s[3] - s[1];
      if (std::fabs(dy) > 1e-9) { double p = (top - s[1]) / dy, q = (low - s[1]) / dy; a = std::max(0.0, std::min(p, q)); b = std::min(1.0, std::max(p, q)); if (a > b) continue; }
      double u = s[0] + a * (s[2] - s[0]), v = s[0] + b * (s[2] - s[0]);
      for (int c = cx(std::min(u, v) - tol); c <= cx(std::max(u, v) + tol); c++) visit(grid[r * (size_t)cols + c]);
    }
  };
  std::vector<std::vector<double>> cuts(n); std::vector<int> met(n, -1);
  auto touch = [&](double px, double py, int j) {  // le point (px, py) tombe-t-il sur le trait j ?
    const double *s = seg + 4 * j; double dx = s[2] - s[0], dy = s[3] - s[1], l2 = dx * dx + dy * dy; if (l2 < 1e-9) return;
    double t = ((px - s[0]) * dx + (py - s[1]) * dy) / l2; if (t <= 0 || t >= 1) return;
    if (std::hypot(s[0] + t * dx - px, s[1] + t * dy - py) <= tol) cuts[j].push_back(t);
  };
  for (int i = 0; i < n; i++) {
    const double *a = seg + 4 * i;
    sweep(i, [&](std::vector<int> &cell) { for (int j : cell) {
      if (met[j] == i) continue;
      met[j] = i;
      const double *b = seg + 4 * j; bool same = level[i] == level[j];
      if (same || (ends[i] & 1)) touch(a[0], a[1], j);
      if (same || (ends[i] & 2)) touch(a[2], a[3], j);
      if (same || (ends[j] & 1)) touch(b[0], b[1], i);
      if (same || (ends[j] & 2)) touch(b[2], b[3], i);
      if (!same) continue;
      double rx = a[2] - a[0], ry = a[3] - a[1], sx = b[2] - b[0], sy = b[3] - b[1], d = rx * sy - ry * sx;
      if (std::fabs(d) < 1e-9) continue;
      double t = ((b[0] - a[0]) * sy - (b[1] - a[1]) * sx) / d, u = ((b[0] - a[0]) * ry - (b[1] - a[1]) * rx) / d;
      if (t > 0 && t < 1 && u > 0 && u < 1) { cuts[i].push_back(t); cuts[j].push_back(u); }
    } });
    sweep(i, [&](std::vector<int> &cell) { if (cell.empty() || cell.back() != i) cell.push_back(i); });
  }
  // points confondus à tol près : un seul carrefour
  const double FINE = std::max(tol, 1.0); std::map<std::pair<int, int>, std::vector<int>> near; std::vector<signed char> at; int count = 0; bool full = false;
  auto node = [&](double x, double y, int lv, bool end) {
    int c = std::floor((x - x0) / FINE), r = std::floor((y - y0) / FINE), best = -1; double d = tol;
    for (int v = r - 1; v <= r + 1; v++) for (int u = c - 1; u <= c + 1; u++) {
      auto it = near.find({v, u}); if (it == near.end()) continue;
      for (int k : it->second) { if (!end && at[k] != lv && at[k] != 127) continue; double q = std::hypot(nodes[2 * k] - x, nodes[2 * k + 1] - y); if (q <= d) { d = q; best = k; } }
    }
    if (best >= 0) { if (end) at[best] = 127; return best; }
    if (count == max_nodes) { full = true; return 0; }
    nodes[2 * count] = x; nodes[2 * count + 1] = y; near[{r, c}].push_back(count); at.push_back(end ? 127 : lv); return count++;
  };
  // les bouts d'abord : ce sont eux qui relient les niveaux
  for (int i = 0; i < n; i++) { const double *s = seg + 4 * i; if (ends[i] & 1) node(s[0], s[1], level[i], true); if (ends[i] & 2) node(s[2], s[3], level[i], true); }
  int m = 0;
  for (int i = 0; i < n && !full; i++) {
    const double *s = seg + 4 * i; auto &c = cuts[i]; std::sort(c.begin(), c.end()); c.push_back(1);
    int from = node(s[0], s[1], level[i], ends[i] & 1);
    for (double t : c) {
      int to = node(s[0] + t * (s[2] - s[0]), s[1] + t * (s[3] - s[1]), level[i], t == 1 && (ends[i] & 2));
      if (to != from) { if (m == max_edges) return -1; edges[2 * m] = from; edges[2 * m + 1] = to; source[m++] = i; }
      from = to;
    }
  }
  *node_count = count;
  return full ? -1 : m;
}
}
