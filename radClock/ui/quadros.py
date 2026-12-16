"""
Servidor de quadros: mostra a tela de um app pygame numa página web e devolve
os toques ao app.

Cópia mestre em prj.painel/quadros/quadros.py. Cada app (infoView, radClock)
leva uma cópia idêntica deste arquivo; mude aqui, rode os testes
(prj.painel/tests) e copie de novo.

Feito para a página-painel do tablet (prj.painel), mas a página de exibição
funciona sozinha em qualquer navegador: http://<pi>:<porta>/

O que ele faz
-------------
- ``GET /``: página de exibição (imagem em tela cheia; toques voltam ao app).
- ``GET /frame.jpg?after=N``: o quadro mais novo, em JPEG, se for mais novo que
  o número N; senão espera até ``WAIT_S`` por um e responde 204 (sem quadro
  novo). A tela parada não gasta nada: ninguém codifica nem envia.
- ``POST /touch?e=down|up&x=..&y=..``: toque na imagem, em pixels da tela do
  app. Vira evento do pygame na thread principal (``post_touches``).

Custo
-----
Só captura a tela quando alguém pediu um quadro nos últimos ``IDLE_S``
segundos e a tela mudou, no máximo ``max_fps`` vezes por segundo. Desligado
(o app não cria o servidor) ou sem ninguém olhando, o custo é zero.

Uso no laço principal do app (sempre na thread que desenha):

    frames = FrameServer(port=8000, touch="mouse")   # "finger" no radClock
    frames.start()                       # False se não deu (porta ocupada...)
    while running:
        frames.post_touches()            # antes de pygame.event.get()
        for event in pygame.event.get():
            ...
        ...desenha...
        frames.offer(screen, changed)    # depois de desenhar
    frames.stop()

Nenhuma falha daqui derruba o app: vai para o log e o app segue como sempre.
Segurança: qualquer um na rede local que abra a página vê a tela e toca nela.
"""
from __future__ import annotations

import collections
import http.server
import io
import logging
import threading
import time
import urllib.parse

import pygame

log = logging.getLogger(__name__)

IDLE_S = 5.0            # sem pedido de quadro há mais que isso = ninguém olhando
WAIT_S = 10.0           # quanto um pedido de quadro espera por um novo
# A página desiste de um pedido sem resposta depois disso e pede de novo: numa
# queda da rede (Wi-Fi, reboot do roteador) a conexão fica pendurada sem erro e,
# sem prazo, a imagem congelava para sempre.
FETCH_LIMIT_S = WAIT_S + 10.0
TOUCH_LIMIT_S = 5.0
MAX_TOUCHES = 64        # toques na fila (o excesso é descartado)
TOUCH_KINDS = ("mouse", "finger")


class FrameServer:
    """
    Servidor HTTP de quadros de um app pygame (ver o docstring do módulo).

    Parâmetros:
        port: porta TCP.
        bind: endereço; "0.0.0.0" = todas as interfaces.
        touch: como o toque entra no app: "mouse" (MOUSEBUTTONDOWN/UP, botão 1)
            ou "finger" (FINGERDOWN/UP, posição de 0 a 1).
        max_fps: limite de capturas por segundo.
        title: título da página de exibição.
    """

    def __init__(self, port: int, bind: str = "0.0.0.0", touch: str = "mouse",
                 max_fps: float = 2.0, title: str = "quadros"):
        if touch not in TOUCH_KINDS:
            raise ValueError(f"touch deve ser um de {TOUCH_KINDS}, não {touch!r}")
        if max_fps <= 0:
            raise ValueError("max_fps deve ser > 0")
        self.port = port
        self.bind = bind
        self.touch = touch
        self.min_interval = 1.0 / max_fps
        self.title = title

        self._cond = threading.Condition()  # guarda tudo abaixo até _touches
        self._jpeg = b""                    # último quadro codificado
        self._seq = 0                       # número do último quadro (0 = nenhum)
        self._size = (0, 0)                 # tamanho da tela do último quadro
        self._last_request = -IDLE_S        # time.monotonic() do último pedido
        self._pending = None                # cópia da tela esperando o codificador
        self._running = False
        self._touches = collections.deque(maxlen=MAX_TOUCHES)

        self._dirty = True                  # a tela mudou desde a última captura
        self._last_capture = -1e9
        self._offer_failed = False          # para registrar o erro uma vez só
        self._httpd = None
        self._threads = []

    # ------------------------------------------------------------ ciclo de vida
    def start(self) -> bool:
        """
        Abre a porta e sobe as threads (HTTP e codificador).

        Retorna:
            True se subiu; False se não deu (o erro vai para o log e o app
            segue sem servidor de quadros).
        """
        try:
            handler = _make_handler(self)
            self._httpd = http.server.ThreadingHTTPServer((self.bind, self.port), handler)
        except OSError as exc:
            log.error("servidor de quadros: porta %s:%d indisponível (%s); seguindo sem ele",
                      self.bind, self.port, exc)
            self._httpd = None
            return False
        self._httpd.daemon_threads = True
        self._running = True
        for target, name in ((self._httpd.serve_forever, "quadros-http"),
                             (self._encode_loop, "quadros-jpeg")):
            thread = threading.Thread(target=target, name=name, daemon=True)
            thread.start()
            self._threads.append(thread)
        log.info("servidor de quadros em http://%s:%d/", self.bind, self.port)
        return True

    def stop(self) -> None:
        """Fecha a porta e acorda quem estiver esperando um quadro."""
        if self._httpd is None:
            return
        with self._cond:
            self._running = False
            self._cond.notify_all()
        self._httpd.shutdown()
        self._httpd.server_close()
        self._httpd = None
        for thread in self._threads:
            thread.join(timeout=2.0)
        self._threads = []

    # ------------------------------------------------- thread principal do app
    def watched(self, now: float | None = None) -> bool:
        """Alguém pediu quadro nos últimos IDLE_S segundos?"""
        if now is None:
            now = time.monotonic()
        with self._cond:
            return now - self._last_request <= IDLE_S

    def offer(self, surface: pygame.Surface, changed: bool = True) -> None:
        """
        Oferece a tela recém-desenhada. Chame depois de desenhar, a cada volta.

        Só copia a tela se alguém estiver olhando, se ela mudou desde a última
        captura e se já passou o intervalo mínimo. A cópia é feita aqui (a
        thread que desenha); codificar em JPEG fica para a outra thread.

        Parâmetros:
            surface: a tela (o retorno de pygame.display.set_mode).
            changed: a tela mudou nesta volta? (o infoView só redesenha quando
                muda; o radClock redesenha sempre: True)
        """
        if self._httpd is None:
            return
        if changed:
            self._dirty = True
        now = time.monotonic()
        if not self._dirty or now - self._last_capture < self.min_interval:
            return
        if not self.watched(now):
            return
        try:
            copy = surface.copy()
        except pygame.error as exc:
            if not self._offer_failed:
                log.error("servidor de quadros: não deu para copiar a tela (%s)", exc)
                self._offer_failed = True
            return
        self._dirty = False
        self._last_capture = now
        with self._cond:
            self._pending = copy            # se o codificador atrasar, vale a mais nova
            self._cond.notify_all()

    def post_touches(self) -> int:
        """
        Põe na fila do pygame os toques que chegaram pela rede. Chame na
        thread principal, antes de ``pygame.event.get()``.

        Retorna:
            Quantos eventos foram postos.
        """
        if self._httpd is None:
            return 0
        posted = 0
        while True:
            try:
                kind, x, y, width, height = self._touches.popleft()
            except IndexError:
                return posted
            pygame.event.post(_touch_event(self.touch, kind, x, y, width, height))
            posted += 1

    # --------------------------------------------------------------- threads
    def _encode_loop(self) -> None:
        """Thread do codificador: transforma a cópia da tela em JPEG."""
        while True:
            with self._cond:
                while self._running and self._pending is None:
                    self._cond.wait()
                if not self._running:
                    return
                surface, self._pending = self._pending, None
            try:
                buffer = io.BytesIO()
                pygame.image.save(surface, buffer, "frame.jpg")
            except (pygame.error, OSError) as exc:
                log.error("servidor de quadros: falha ao gerar o JPEG (%s)", exc)
                continue
            with self._cond:
                self._jpeg = buffer.getvalue()
                self._size = surface.get_size()
                self._seq += 1
                self._cond.notify_all()

    def _wait_frame(self, after: int) -> tuple[int, bytes, tuple[int, int]] | None:
        """
        Thread HTTP: espera um quadro de número maior que ``after``.

        Retorna:
            (número, JPEG, (largura, altura)), ou None se não veio nenhum em
            WAIT_S segundos (ou o servidor parou).
        """
        deadline = time.monotonic() + WAIT_S
        with self._cond:
            while self._running:
                self._last_request = time.monotonic()
                if self._seq > after:
                    return self._seq, self._jpeg, self._size
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                # acorda de vez em quando para manter _last_request em dia:
                # quem espera também está olhando
                self._cond.wait(min(left, IDLE_S / 2))
        return None

    def _add_touch(self, kind: str, x: int, y: int) -> bool:
        """Thread HTTP: guarda um toque válido (dentro do último quadro)."""
        with self._cond:
            width, height = self._size
        if kind not in ("down", "up") or not (0 <= x < width and 0 <= y < height):
            return False
        self._touches.append((kind, x, y, width, height))
        return True


def _touch_event(touch: str, kind: str, x: int, y: int,
                 width: int, height: int) -> pygame.event.Event:
    """
    Monta o evento do pygame para um toque.

    "mouse": clique do botão esquerdo na posição (como o SDL faz com o toque
    no desktop). "finger": dedo com posição de 0 a 1, como o SDL entrega o
    toque no kmsdrm; o +0,5 põe o ponto no meio do pixel, para quem converte
    de volta com int(x * largura) cair no mesmo pixel.
    """
    if touch == "mouse":
        etype = pygame.MOUSEBUTTONDOWN if kind == "down" else pygame.MOUSEBUTTONUP
        return pygame.event.Event(etype, pos=(x, y), button=1, touch=False, remote=True)
    etype = pygame.FINGERDOWN if kind == "down" else pygame.FINGERUP
    return pygame.event.Event(etype, x=(x + 0.5) / width, y=(y + 0.5) / height,
                              dx=0.0, dy=0.0, touch_id=0, finger_id=0,
                              pressure=1.0, remote=True)


def _make_handler(server: FrameServer) -> type:
    """Classe de tratador HTTP ligada a este servidor de quadros."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):     # silencia o log de cada pedido
            log.debug("%s " + fmt, self.address_string(), *args)

        def _send(self, status: int, body: bytes = b"", ctype: str = "",
                  headers: dict | None = None) -> None:
            self.send_response(status)
            self.send_header("Cache-Control", "no-store")
            if ctype:
                self.send_header("Content-Type", ctype)
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            if url.path == "/":
                page = (VIEWER_HTML.replace("{{TITLE}}", _html_escape(server.title))
                        .replace("{{FETCH_LIMIT_MS}}", str(int(FETCH_LIMIT_S * 1000)))
                        .replace("{{TOUCH_LIMIT_MS}}", str(int(TOUCH_LIMIT_S * 1000))))
                self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            elif url.path == "/frame.jpg":
                query = urllib.parse.parse_qs(url.query)
                try:
                    after = int(query.get("after", ["0"])[0])
                except ValueError:
                    after = 0
                frame = server._wait_frame(after)
                if frame is None:
                    self._send(204)
                    return
                seq, jpeg, (width, height) = frame
                self._send(200, jpeg, "image/jpeg",
                           {"X-Seq": str(seq), "X-Width": str(width), "X-Height": str(height)})
            else:
                self._send(404, b"nada aqui\n", "text/plain; charset=utf-8")

        def do_POST(self):
            url = urllib.parse.urlsplit(self.path)
            if url.path != "/touch":
                self._send(404, b"nada aqui\n", "text/plain; charset=utf-8")
                return
            query = urllib.parse.parse_qs(url.query)
            try:
                kind = query["e"][0]
                x = int(query["x"][0])
                y = int(query["y"][0])
            except (KeyError, ValueError):
                self._send(400, b"esperado e=down|up, x e y inteiros\n", "text/plain; charset=utf-8")
                return
            if server._add_touch(kind, x, y):
                self._send(204)
            else:
                self._send(400, b"toque fora da tela\n", "text/plain; charset=utf-8")

    return Handler


def _html_escape(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace('"', "&quot;"))


# Página de exibição. Roda no Chrome 81 do tablet (Android 4.4): sem ?. ?? ||=
# replaceChildren etc. A imagem é ajustada à janela sem distorcer
# (object-fit: contain); um toque é convertido de volta para pixels da tela do
# app. Dentro da página-painel, para de pedir quadros quando escondida.
VIEWER_HTML = """<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{TITLE}}</title>
<style>
html, body { margin: 0; height: 100%; background: #000; overflow: hidden; }
#quadro, #toque { position: absolute; top: 0; left: 0; width: 100%; height: 100%; }
#quadro { object-fit: contain; }
/* camada transparente por cima: um toque longo numa <img> abriria o menu "salvar imagem" */
#toque { touch-action: none; -webkit-touch-callout: none; -webkit-user-select: none; user-select: none; }
#msg { position: absolute; left: 12px; bottom: 12px; color: #9aa3b2;
       font: 14px system-ui, sans-serif; background: rgba(0,0,0,.6); padding: 4px 8px; }
#msg[hidden] { display: none; }
</style>
</head>
<body>
<img id="quadro" alt="">
<div id="toque"></div>
<div id="msg">conectando…</div>
<script>
"use strict";
const img = document.getElementById("quadro");
const toque = document.getElementById("toque");
const msg = document.getElementById("msg");
let seq = 0, largura = 0, altura = 0, urlAtual = null;
let ativa = true, pedindo = false;
let fila = Promise.resolve();   // os toques vão em ordem (um "up" não passa o "down")

// fetch com prazo: numa queda da rede a conexão fica pendurada sem erro nenhum.
function buscar(url, opcoes, limiteMs) {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), limiteMs);
  opcoes.signal = ctl.signal;
  return fetch(url, opcoes).finally(() => clearTimeout(timer));
}

// Pede o próximo quadro; o servidor só responde quando há um novo (ou 204).
function pedir() {
  if (!ativa) { pedindo = false; return; }
  pedindo = true;
  // o prazo cobre também a leitura do corpo (r.blob() dentro do mesmo fetch)
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), {{FETCH_LIMIT_MS}});
  fetch("frame.jpg?after=" + seq, { cache: "no-store", signal: ctl.signal })
    .then(r => {
      if (r.status === 204) return null;
      if (!r.ok) throw new Error("HTTP " + r.status);
      seq = Number(r.headers.get("X-Seq"));
      largura = Number(r.headers.get("X-Width"));
      altura = Number(r.headers.get("X-Height"));
      return r.blob();
    })
    .finally(() => clearTimeout(timer))
    .then(b => {
      if (b) {
        const url = URL.createObjectURL(b);
        img.src = url;
        if (urlAtual) URL.revokeObjectURL(urlAtual);
        urlAtual = url;
        msg.hidden = true;
      }
      setTimeout(pedir, 0);
    })
    .catch(() => {
      msg.textContent = "sem conexão; tentando de novo…";
      msg.hidden = false;
      setTimeout(pedir, 2000);
    });
}

// Posição do toque -> pixel da tela do app (descontando as faixas do "contain").
function pixel(ev) {
  if (!largura || !altura) return null;
  const r = toque.getBoundingClientRect();
  const escala = Math.min(r.width / largura, r.height / altura);
  const x = Math.floor((ev.clientX - r.left - (r.width - largura * escala) / 2) / escala);
  const y = Math.floor((ev.clientY - r.top - (r.height - altura * escala) / 2) / escala);
  if (x < 0 || y < 0 || x >= largura || y >= altura) return null;
  return { x: x, y: y };
}

let ultimo = null;   // onde o dedo desceu (o "up" fora da imagem usa este ponto)

function enviar(e, p) {
  fila = fila.then(() => buscar("touch?e=" + e + "&x=" + p.x + "&y=" + p.y,
                                { method: "POST" }, {{TOUCH_LIMIT_MS}}))
             .catch(() => {});
}

toque.addEventListener("pointerdown", ev => {
  ev.preventDefault();
  const p = pixel(ev);
  if (!p) return;
  toque.setPointerCapture(ev.pointerId);
  ultimo = p;
  enviar("down", p);
});
toque.addEventListener("pointerup", ev => {
  if (!ultimo) return;
  enviar("up", pixel(ev) || ultimo);
  ultimo = null;
});
toque.addEventListener("pointercancel", () => {
  if (ultimo) enviar("up", ultimo);
  ultimo = null;
});
toque.addEventListener("contextmenu", ev => ev.preventDefault());

// Página-painel: {painel: "ativa" | "pausa"}.
window.addEventListener("message", ev => {
  if (!ev.data || !ev.data.painel) return;
  ativa = ev.data.painel === "ativa";
  if (ativa && !pedindo) pedir();
});

pedir();
</script>
</body>
</html>
"""
