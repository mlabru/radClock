"""
Base do escopo: fundo, mapa, eco de chuva e anéis, em cache.

É a parte estática do escopo, refeita só quando muda:

1. ``_build_map``     fundo + mapa (opaco)           -> ao trocar o alcance
2. ``_build_overlay`` cruz, anéis, rótulos (alfa)    -> ao trocar o alcance
3. ``surface``        mapa + eco de chuva + overlay  -> ao trocar o alcance
                                                        ou o quadro de eco mostrado

A cada quadro o ``render.Renderer`` só faz o blit opaco do resultado e
desenha por cima o que se move (feixe, aeronaves, rótulos). Separado do
``render`` por coesão: nada aqui depende do tráfego.

Os rótulos do mapa passam pelo declutter (``place``) dentro de ``_build_map``,
então não custam nada por quadro.
"""
from __future__ import annotations

from math import cos, radians, sin

import pygame

from radClock.core.echo import EchoFrame
from radClock.core.maplayer import MapLayer
from radClock.ui.declutter import Label, place
from radClock.ui.echoview import EchoSurfaces
from radClock.ui.mapsymbols import draw_map_symbol
from radClock.ui.palette import BG, CROSS, MASK_KEY_COLOR, RING, RING_TXT, Color, ui_font


class ScopeBase:
    """Mapa + eco + anéis do escopo, com cache.

    Uso (ver render.Renderer.draw):
        base = ScopeBase(side, cx, cy, r_px, layers)
        base.echo_surfaces.keep_only(quadros_deste_alcance)    # a cada quadro
        screen.blit(base.surface(alcance, quadro_de_eco), (0, 0))
    """

    def __init__(self, side: int, cx: int, cy: int, r_px: int, layers: list[MapLayer]):
        """
        Parâmetros:
            side: lado do escopo quadrado (px).
            cx, cy: centro do escopo (px).
            r_px: raio útil do escopo (px).
            layers: camadas de mapa já projetadas.
        """
        self.side = side
        self.cx = cx
        self.cy = cy
        self.r_px = r_px
        self.layers = layers
        self.font_medium = ui_font(15)
        self.font_small = ui_font(12)

        self._layers_range: float | None = None             # alcance de _map/_overlay
        self._map: pygame.Surface | None = None             # fundo + mapa (opaco)
        self._overlay: pygame.Surface | None = None         # anéis/rótulos (transparente)
        self._base: pygame.Surface | None = None            # composição final
        self._base_key: tuple | None = None                 # (alcance, versão do eco)
        self.echo_surfaces = EchoSurfaces()                 # quadro de eco -> Surface

    def surface(self, rng: float, echo: EchoFrame | None) -> pygame.Surface:
        """Devolve a base do escopo (mapa + eco + anéis), refazendo só o que mudou.

        Parâmetros:
            rng: alcance em km.
            echo: quadro de eco a mostrar, ou None.

        Retorno:
            Superfície side x side pronta para blit.
        """
        if self._layers_range != rng:
            self._map = self._build_map(rng)
            self._overlay = self._build_overlay(rng)
            self._layers_range = rng

        # eco reprojetado para outro alcance (troca em andamento) não é mostrado
        if echo is not None and echo.range_km != rng:
            echo = None

        echo_version = echo.version if echo is not None else None
        key = (rng, echo_version)
        if key == self._base_key:
            return self._base

        base = self._map.copy()
        if echo is not None:
            base.blit(self.echo_surfaces.surface(echo), (0, 0))
        base.blit(self._overlay, (0, 0))
        self._base = base
        self._base_key = key
        return base

    def _build_map(self, rng: float) -> pygame.Surface:
        """Fundo + linhas e pontos do mapa, recortados no círculo do escopo.

        Só roda ao trocar o alcance (o resultado fica em cache).
        """
        surf = pygame.Surface((self.side, self.side))
        surf.fill(BG)
        px_per_km = self.r_px / rng
        # 5 % de folga: um segmento que sai do círculo ainda é desenhado até a borda
        limit_sq = (rng * 1.05) ** 2

        for layer in self.layers:
            if not layer.visible(rng):          # pistas, eixos: só nos alcances curtos
                continue
            for line in layer.lines_km:
                self._draw_map_line(surf, line, layer.color, px_per_km, limit_sq)

        self._draw_map_points(surf, rng, px_per_km)
        self._clip_to_scope_circle(surf)
        return surf

    def _draw_map_line(self, surf: pygame.Surface, line: list[tuple[float, float]],
                       color: Color, px_per_km: float, limit_sq: float) -> None:
        """Desenha uma linha do mapa, só os segmentos com uma ponta dentro do alcance.

        Os segmentos visíveis consecutivos formam uma "corrida" desenhada com uma
        única chamada a draw.lines (bem mais rápido que um draw.line por segmento).

        Parâmetros:
            line: pontos (leste, norte) em km a partir da estação.
            limit_sq: quadrado da distância máxima (km²) para um ponto contar como dentro.
        """
        run: list[tuple[float, float]] = []
        previous_inside = False
        previous_point = None
        for east_km, north_km in line:
            inside = east_km * east_km + north_km * north_km <= limit_sq
            point = (self.cx + east_km * px_per_km, self.cy - north_km * px_per_km)
            segment_visible = previous_point is not None and (inside or previous_inside)
            if segment_visible:
                if not run:
                    run.append(previous_point)
                run.append(point)
            else:
                if len(run) >= 2:
                    pygame.draw.lines(surf, color, False, run)
                run = []
            previous_inside = inside
            previous_point = point
        if len(run) >= 2:
            pygame.draw.lines(surf, color, False, run)

    def _draw_map_points(self, surf: pygame.Surface, rng: float, px_per_km: float) -> None:
        """Aeroportos, navaids e fixos: símbolo + rótulo sem sobreposição.

        Roda só ao trocar o alcance (vai para a superfície do mapa), então o
        declutter aqui não pesa. Os rótulos escolhem lugar na ordem das
        camadas: aeroportos antes de navaids, na saída do make_map.py.
        """
        symbols: list[pygame.Rect] = []
        labels: list[tuple[Label, pygame.Surface]] = []
        for layer in self.layers:
            if not layer.visible(rng) or not layer.points:
                continue
            show_labels = layer.labels_visible(rng)
            for index, point in enumerate(layer.points):
                if point.e * point.e + point.n * point.n > rng * rng:
                    continue
                x = round(self.cx + point.e * px_per_km)
                y = round(self.cy - point.n * px_per_km)
                symbols.append(draw_map_symbol(surf, point.kind, x, y, layer.color, point.size))
                if show_labels and point.label:
                    text = self.font_small.render(point.label, True, layer.color)
                    label = Label(f"{id(layer)}:{index}", x, y, text.get_width(),
                                  text.get_height())
                    labels.append((label, text))

        placed = place([label for label, _ in labels], symbols, pygame.Rect(0, 0, self.side, self.side),
                       leaders=False, fits=self._rect_inside_scope)
        for label, text in labels:
            placement = placed.get(label.key)
            if placement is not None:
                surf.blit(text, placement.rect.topleft)

    def _rect_inside_scope(self, rect: pygame.Rect) -> bool:
        """True se os 4 cantos do retângulo estão dentro do círculo.

        Um rótulo de mapa cortado pela borda do escopo não serve.
        """
        limit_sq = (self.r_px - 2) ** 2
        for x, y in (rect.topleft, rect.topright, rect.bottomleft, rect.bottomright):
            if (x - self.cx) ** 2 + (y - self.cy) ** 2 > limit_sq:
                return False
        return True

    def _clip_to_scope_circle(self, surf: pygame.Surface) -> None:
        """Pinta de BG tudo o que está fora do círculo do escopo."""
        mask = pygame.Surface((self.side, self.side))
        mask.fill(BG)
        pygame.draw.circle(mask, MASK_KEY_COLOR, (self.cx, self.cy), self.r_px)
        mask.set_colorkey(MASK_KEY_COLOR)      # o círculo vira "furo" na máscara
        surf.blit(mask, (0, 0))

    def _build_overlay(self, rng: float) -> pygame.Surface:
        """Cruz, 4 anéis com a distância, unidade "km" e pontos cardeais.

        Fica por cima do eco, como no firmware: chuva forte não apaga os anéis.
        """
        surf = pygame.Surface((self.side, self.side), pygame.SRCALPHA)
        cx = self.cx
        cy = self.cy
        pygame.draw.line(surf, CROSS, (0, cy), (self.side, cy))
        pygame.draw.line(surf, CROSS, (cx, 0), (cx, self.side))

        # rótulo de cada anel a 45° (NE), longe dos eixos e dos pontos cardeais
        label_angle = radians(45)
        for ring in (1, 2, 3, 4):
            radius = self.r_px * ring // 4
            pygame.draw.circle(surf, RING, (cx, cy), radius, 1)
            text = self.font_small.render(f"{rng * ring / 4:g}", True, RING_TXT)
            x = cx + radius * sin(label_angle) + 2
            y = cy - radius * cos(label_angle) - text.get_height()
            surf.blit(text, (x, y))

        unit = self.font_small.render("km", True, RING_TXT)
        surf.blit(unit, (self.side - unit.get_width() - 6, self.side - unit.get_height() - 4))

        cardinals = (("N", 0, -1), ("S", 0, 1), ("E", 1, 0), ("W", -1, 0))
        inset = self.r_px - 12
        for letter, dir_x, dir_y in cardinals:
            text = self.font_medium.render(letter, True, RING_TXT)
            x = cx + dir_x * inset - text.get_width() / 2
            y = cy + dir_y * inset - text.get_height() / 2
            # desloca a letra para fora da linha da cruz, que a cortaria ao meio
            if dir_x == 0:
                x += 6
            else:
                y += 6
            surf.blit(text, (x, y))
        return surf
