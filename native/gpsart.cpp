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
}
