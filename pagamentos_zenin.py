# pagamentos_zenin.py
# Pagamentos Zenin - Bot de vendas com PIX (Discord)
# Recursos chave:
# - Painéis de vendas com SELECT direto (visual premium)
# - Carrinho em PRIVATE THREAD no mesmo canal do produto (apenas comprador + bot)
# - Fluxo completo: revisar, editar, cupom, cancelar, pagar
# - PIX Dinâmico (Mercado Pago) e PIX Estático
# - Mensagens temporárias (30min) sem botão de ignorar
# - Timeout de carrinho (60min) com encerramento automático + DM
# - Logs completos em canal configurado
#
# Requisitos: Python 3.11+, discord.py 2.3+, python-dotenv, requests, aiohttp, qrcode[pil], mercadopago, fastapi, uvicorn

from __future__ import annotations

import os
import io
import sys
import re
import json
import time
import base64
import asyncio
import logging
import contextlib
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

# ===== Checagem de dependências =====
REQUIRED = [
    ("discord", "discord.py >= 2.3"),
    ("dotenv", "python-dotenv"),
    ("requests", "requests"),
    ("aiohttp", "aiohttp"),
    ("qrcode", "qrcode[pil]"),
    ("mercadopago", "mercadopago"),
    ("fastapi", "fastapi"),
    ("uvicorn", "uvicorn"),
]
missing, versions = [], []
for mod, desc in REQUIRED:
    try:
        m = __import__(mod)
        versions.append(f"{mod}={getattr(m,'__version__','OK')}")
    except Exception:
        missing.append((mod, desc))
if missing:
    sys.stderr.write("[!] Dependências ausentes:\n")
    for mod, desc in missing:
        sys.stderr.write(f"  - {mod} (instale: {desc})\n")
    sys.stderr.write("=> pip install -U discord.py python-dotenv requests aiohttp qrcode[pil] mercadopago fastapi uvicorn\n\n")
else:
    print("[i] Versões:", ", ".join(versions))

# ===== Imports após checagem =====
import requests
import qrcode
from fastapi import FastAPI, Request, Header
from fastapi.responses import JSONResponse
import uvicorn

import discord
from discord import app_commands
from discord.ext import tasks

from dotenv import load_dotenv
load_dotenv()

# ===== .env / Config =====
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "")
GUILD_ID_DEV = int(os.getenv("GUILD_ID_DEV", "0") or 0)
LOG_CHANNEL_ID = int(os.getenv("LOG_CHANNEL_ID", "0") or 0)
ADMIN_ROLE_NAME = os.getenv("ADMIN_ROLE_NAME", "Admin")
ROLE_CUSTOMER_ID = int(os.getenv("ROLE_CUSTOMER_ID", "0") or 0)
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
SYNC_GLOBAL = os.getenv("SYNC_GLOBAL", "false").lower() == "true"

PIX_MODE = os.getenv("PIX_MODE", "dynamic").lower()  # dynamic | static

# Mercado Pago
MP_ACCESS_TOKEN = os.getenv("MP_ACCESS_TOKEN", "")

# PIX estático
PIX_STATIC_KEY = os.getenv("PIX_STATIC_KEY", "")
PIX_RECEIVER_NAME = os.getenv("PIX_RECEIVER_NAME", "Pagamentos Zenin")[:25]
PIX_CITY = os.getenv("PIX_CITY", "SAO PAULO")[:15]
PIX_DESCRIPTION = os.getenv("PIX_DESCRIPTION", "Pedido Zenin")[:72]

# Webhook
ENABLE_WEBHOOK = os.getenv("ENABLE_WEBHOOK", "false").lower() == "true"
WEBHOOK_PORT = int(os.getenv("WEBHOOK_PORT", "8787") or 8787)
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")

# UX
CART_TIMEOUT_MINUTES = int(os.getenv("CART_TIMEOUT_MINUTES", "60") or 60)
MESSAGE_TIMEOUT_MINUTES = int(os.getenv("MESSAGE_TIMEOUT_MINUTES", "30") or 30)

# Token tips
if not os.path.exists(".env"):
    print("[AVISO] .env não encontrado; crie a partir do .env.example.")
TOKEN_RE = re.compile(r'^[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+$')
if not DISCORD_TOKEN:
    print("[ERRO] DISCORD_TOKEN não definido no .env.")
elif not TOKEN_RE.match(DISCORD_TOKEN.strip()):
    print("[AVISO] O valor em DISCORD_TOKEN não parece um Bot Token. Gere/cole corretamente.")

# ===== Logging =====
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("zenin")

# ===== Discord =====
intents = discord.Intents.default()
intents.guilds = True
intents.members = True

bot = discord.Client(intents=intents)
tree = app_commands.CommandTree(bot)

# ===== Estruturas =====
@dataclass
class OrderItem:
    product_id: str   # "panel:<panel>:<product>"
    variation: str
    quantity: int
    unit_price: float
    @property
    def subtotal(self) -> float:
        return self.quantity * self.unit_price

@dataclass
class Order:
    id: str
    user_id: int
    items: List[OrderItem]
    status: str = "created"  # created|awaiting_payment|paid|cancelled|expired
    payment_mode: str = PIX_MODE  # dynamic|static
    mp_payment_id: Optional[str] = None
    mp_external_ref: Optional[str] = None
    pix_qr_png: Optional[bytes] = None
    pix_copy_code: Optional[str] = None
    cart_channel_id: Optional[int] = None  # thread id
    last_touch_ts: float = field(default_factory=lambda: time.time())
    coupon_pct: float = 0.0

@dataclass
class PanelProduct:
    name: str
    quantity: int
    price: float
    details: str = ""

@dataclass
class SalesPanel:
    name: str
    title: str
    description: str
    image_url: Optional[str]
    auto_delivery: bool
    channel_id: int
    message_id: Optional[int] = None
    products: List[PanelProduct] = field(default_factory=list)
    created_by: Optional[int] = None

ORDERS: Dict[str, Order] = {}
PAYMENT_TO_ORDER: Dict[str, str] = {}
PANELS: Dict[str, SalesPanel] = {}
PENDING_PANEL_CREATION: Dict[int, Dict] = {}
MESSAGES_TO_DELETE: Dict[int, float] = {}  # msg_id -> delete_at_ts

# ===== Cores/Helpers =====
PALETTE_GREEN = 0x10B981
PALETTE_BLUE  = 0x2563EB
PALETTE_PURPLE= 0x7C3AED
PALETTE_GRAY  = 0x6B7280
PALETTE_RED   = 0xEF4444
PALETTE_GOLD  = 0xF59E0B

def money(v: float) -> str:
    return f"R${v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")

def ensure_admin(inter: discord.Interaction) -> bool:
    if inter.user.guild_permissions.administrator:
        return True
    role = discord.utils.get(inter.user.roles, name=ADMIN_ROLE_NAME)
    return bool(role)

def stylize_description(txt: str) -> str:
    if not txt: return ""
    out = []
    for line in txt.splitlines():
        s = line.strip()
        if not s: continue
        if s.startswith("-"):
            out.append(f"✅ {s[1:].strip()}")
        else:
            out.append(s)
    return "\n".join(out)

def gen_order_id() -> str:
    return f"{int(time.time())}-{os.urandom(3).hex()[:6]}"

def order_total(items: List[OrderItem]) -> float:
    return sum(x.subtotal for x in items)

def total_with_coupon(o: Order) -> float:
    base = order_total(o.items)
    return max(0.0, base * (1 - o.coupon_pct/100)) if o.coupon_pct > 0 else base

# ===== PIX Estático =====
def _emv(id: str, value: str) -> str:
    return f"{id}{len(value):02d}{value}"

def _crc16(payload: str) -> str:
    crc = 0xFFFF
    for ch in payload.encode("utf-8"):
        crc ^= ch << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if (crc & 0x8000) else ((crc << 1) & 0xFFFF)
    return f"{crc:04X}"

def build_pix_static_brcode(key: str, name: str, city: str, value: float, description: str, txid: str="ZENIN") -> str:
    payload_format_indicator = _emv("00", "01")
    point_of_initiation = _emv("01", "12")
    gui = _emv("00", "br.gov.bcb.pix")
    keyf = _emv("01", key)
    desc = _emv("02", description[:72])
    mai = _emv("26", gui + keyf + desc)
    merchant_cat = _emv("52", "0000")
    merchant_currency = _emv("53", "986")
    amount = _emv("54", f"{value:.2f}")
    country_code = _emv("58", "BR")
    namef = _emv("59", name)
    cityf = _emv("60", city)
    txid_field = _emv("05", txid[:25])
    add_data = _emv("62", txid_field)
    parcial = payload_format_indicator + point_of_initiation + mai + merchant_cat + merchant_currency + amount + country_code + namef + cityf + add_data + "6304"
    return parcial + _crc16(parcial)

def qrcode_png_from_text(data: str) -> bytes:
    qr = qrcode.QRCode(version=4, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=2)
    qr.add_data(data); qr.make(fit=True)
    buf = io.BytesIO(); qr.make_image(fill_color="black", back_color="white").save(buf, format="PNG")
    return buf.getvalue()

# ===== Mercado Pago =====
MP_API = "https://api.mercadopago.com"

def mp_headers() -> Dict[str, str]:
    return {"Authorization": f"Bearer {MP_ACCESS_TOKEN}", "Content-Type": "application/json"}

def mp_create_pix_payment(amount: float, external_reference: str, description: str, payer_email: str="comprador@zenin.dev") -> Tuple[str, str, bytes]:
    payload = {
        "transaction_amount": round(amount,2),
        "description": description,
        "payment_method_id": "pix",
        "payer": {"email": payer_email},
        "external_reference": external_reference,
        "metadata": {"project":"pagamentos_zenin", "order_ref": external_reference},
    }
    r = requests.post(f"{MP_API}/v1/payments", headers=mp_headers(), data=json.dumps(payload), timeout=30)
    if r.status_code >= 300: raise RuntimeError(f"Mercado Pago create error: {r.status_code} {r.text}")
    data = r.json()
    pid = str(data.get("id"))
    trans = (data.get("point_of_interaction") or {}).get("transaction_data") or {}
    copia = trans.get("qr_code"); b64 = trans.get("qr_code_base64")
    if not (pid and copia and b64): raise RuntimeError(f"Mercado Pago response missing fields: {data}")
    return pid, copia, base64.b64decode(b64)

def mp_get_status(payment_id: str) -> str:
    r = requests.get(f"{MP_API}/v1/payments/{payment_id}", headers=mp_headers(), timeout=30)
    if r.status_code >= 300: raise RuntimeError(f"Mercado Pago status error: {r.status_code} {r.text}")
    return str(r.json().get("status") or "")

# ===== Webhook opcional =====
fast = FastAPI(title="Zenin Webhook")

@fast.get("/")
async def root():
    return {"ok": True, "name": "pagamentos_zenin"}

@fast.post("/mp/webhook")
async def mp_webhook(request: Request, x_webhook_secret: Optional[str] = Header(None)):
    secret_query = request.query_params.get("secret")
    if WEBHOOK_SECRET and (x_webhook_secret != WEBHOOK_SECRET and secret_query != WEBHOOK_SECRET):
        return JSONResponse({"error":"forbidden"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error":"invalid json"}, status_code=400)

    with contextlib.suppress(Exception):
        pid = str(((body or {}).get("data") or {}).get("id") or "")
    if not pid:
        return {"ok": True}

    order_id = PAYMENT_TO_ORDER.get(pid)
    try:
        status = mp_get_status(pid)
    except Exception as e:
        log.error(f"[webhook] status error: {e}")
        return {"ok": True}

    if order_id and status == "approved":
        await mark_paid_and_notify(order_id, reason="webhook")
    elif order_id and status in {"rejected", "cancelled"}:
        o = ORDERS.get(order_id)
        if o and o.status != "paid":
            o.status = "cancelled"
            await notify_order_update(order_id, f"❌ Pagamento **{status}** pelo gateway.")
            await close_cart(order_id, reason="Compra cancelada (gateway)")
    return {"ok": True}

def run_webhook_server():
    import threading
    threading.Thread(
        target=lambda: uvicorn.run(fast, host="0.0.0.0", port=WEBHOOK_PORT, log_level="warning"),
        daemon=True
    ).start()
    log.info(f"[webhook] FastAPI rodando na porta {WEBHOOK_PORT}")

# ===== Painéis (embed + select) =====
def render_panel_embed(panel: SalesPanel) -> discord.Embed:
    badge = "⚡ **Entrega Automática!**" if panel.auto_delivery else "📦 **Entrega Manual**"
    desc = stylize_description(panel.description)
    full = f"{badge}\n\n{desc}" if desc else badge
    emb = discord.Embed(
        title=panel.title,
        description=full[:4096],
        color=PALETTE_PURPLE if panel.auto_delivery else PALETTE_GRAY
    )
    if panel.image_url:
        emb.set_image(url=panel.image_url)
    emb.set_footer(text=f"🛡️ Pagamentos Zenin • Painel: {panel.name}")
    return emb

class PanelOptionsSelect(discord.ui.Select):
    def __init__(self, panel: SalesPanel):
        opts = []
        for p in panel.products[:25]:
            opts.append(discord.SelectOption(
                label=p.name[:100],
                description=f"Preço: {money(p.price)} | Estoque: {p.quantity}"
            ))
        super().__init__(placeholder="Clique aqui para ver as opções", min_values=1, max_values=1, options=opts)
        self.panel_name = panel.name

    async def callback(self, interaction: discord.Interaction):
        panel = PANELS.get(self.panel_name)
        if not panel:
            await ephemeral_deleteable(interaction, "Painel não encontrado."); return
        prod = next((x for x in panel.products if x.name == self.values[0]), None)
        if not prod:
            await ephemeral_deleteable(interaction, "Produto não encontrado."); return
        if prod.quantity <= 0:
            await ephemeral_deleteable(interaction, "Este item está sem estoque no momento."); return

        desc = f"**Preço:** {money(prod.price)}\n**Estoque:** {prod.quantity}\n\n{prod.details or ''}"
        e = discord.Embed(title=f"🛒 {prod.name}", description=desc, color=PALETTE_BLUE)
        if panel.image_url:
            e.set_thumbnail(url=panel.image_url)
        await interaction.response.send_message(embed=e, ephemeral=True, view=BuyFromPanelView(panel.name, prod.name))

class PanelOptionsView(discord.ui.View):
    def __init__(self, panel: SalesPanel):
        super().__init__(timeout=None)
        if panel.products:
            self.add_item(PanelOptionsSelect(panel))

# Atualização do painel
async def refresh_panel_message(panel: SalesPanel):
    try:
        channel = bot.get_channel(panel.channel_id)
        if not channel or not panel.message_id:
            return
        msg = await channel.fetch_message(panel.message_id)
        await msg.edit(embed=render_panel_embed(panel), view=PanelOptionsView(panel))
    except Exception as e:
        log.error(f"[painel] Falha ao atualizar painel '{panel.name}': {e}")

# ===== Carrinho (private thread no mesmo canal) =====
async def log_action(text: str):
    if not LOG_CHANNEL_ID:
        return
    ch = bot.get_channel(LOG_CHANNEL_ID)
    if ch:
        with contextlib.suppress(Exception):
            await ch.send(text)

def find_order_by_channel(channel_id: Optional[int]) -> Optional[Order]:
    if not channel_id:
        return None
    for o in ORDERS.values():
        if o.cart_channel_id == channel_id:
            return o
    return None

async def ephemeral_deleteable(interaction: discord.Interaction, content: str):
    """Responde ephemeral e, se for num canal de carrinho, publica uma cópia temporária (30min) no thread."""
    # ephemeral
    try:
        await interaction.response.send_message(content, ephemeral=True)
    except discord.errors.InteractionResponded:
        await interaction.followup.send(content, ephemeral=True)

    # mensagem temporária no carrinho (se for o caso)
    o = find_order_by_channel(getattr(interaction, "channel_id", None))
    if o:
        try:
            m = await interaction.channel.send(f"ℹ️ {content}")
            await schedule_autodelete(m)
        except Exception:
            pass

async def schedule_autodelete(msg: discord.Message):
    """Remove a mensagem após MESSAGE_TIMEOUT_MINUTES (sem botão de ignorar)."""
    MESSAGES_TO_DELETE[msg.id] = time.time() + MESSAGE_TIMEOUT_MINUTES * 60

@tasks.loop(seconds=20)
async def sweep_messages():
    """Remove mensagens vencidas (procura em canais e threads)."""
    now = time.time()
    to_del = [mid for mid, ts in list(MESSAGES_TO_DELETE.items()) if ts <= now]
    if not to_del:
        return
    for guild in bot.guilds:
        channels = list(guild.text_channels) + list(guild.threads)
        for mid in list(to_del):
            for ch in channels:
                with contextlib.suppress(Exception):
                    m = await ch.fetch_message(mid)
                    if m and m.author == bot.user:
                        await m.delete()
                        MESSAGES_TO_DELETE.pop(mid, None)
                        to_del.remove(mid)
                        break

async def create_private_cart_space(interaction: discord.Interaction, order: Order) -> discord.Thread:
    """Cria um PRIVATE THREAD no mesmo canal do produto, adiciona o comprador e retorna o thread."""
    if not isinstance(interaction.channel, (discord.TextChannel, discord.ForumChannel, discord.VoiceChannel)):
        raise RuntimeError("O carrinho só pode ser criado a partir de um canal de texto.")

    # Tenta criar um private thread sem mensagem inicial
    try:
        thread = await interaction.channel.create_thread(
            name=f"🛒・cart-{order.id.split('-')[0]}",
            type=discord.ChannelType.private_thread,
            auto_archive_duration=60,  # 1h (bônus ao nosso watchdog de 60min)
            reason="Carrinho Pagamentos Zenin"
        )
    except discord.Forbidden:
        # Sem permissão para private threads → tenta fallback criando canal privado temporário
        guild = interaction.guild
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user:    discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
            guild.me:            discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, manage_messages=True),
        }
        ch = await guild.create_text_channel(name=f"🛒・cart-{order.id.split('-')[0]}", overwrites=overwrites, reason="Carrinho (fallback)")
        order.cart_channel_id = ch.id
        await log_action(f"🟡 Private thread indisponível; fallback para canal privado: {ch.mention} • Pedido #{order.id}")
        return ch  # type: ignore

    # Adiciona comprador ao thread privado
    with contextlib.suppress(Exception):
        await thread.add_user(interaction.user)

    order.cart_channel_id = thread.id
    await log_action(f"🟢 Carrinho (private thread) criado para <@{order.user_id}> • {thread.mention} • Pedido #{order.id}")
    return thread

async def close_cart(order_id: str, reason: str):
    """Fecha o thread/canal do carrinho, envia DM e loga."""
    o = ORDERS.get(order_id)
    if not o:
        return
    ch = bot.get_channel(o.cart_channel_id) if o.cart_channel_id else None

    # DM ao comprador
    user = bot.get_user(o.user_id)
    if user:
        try:
            if o.status == "paid":
                msg = ("💚 Muito obrigado pela sua compra! Você é incrível por confiar na nossa loja 🙏\n"
                       "Esperamos que volte em breve! Se puder, deixe sua avaliação — isso ajuda demais nosso crescimento ✨")
            elif o.status == "expired":
                msg = "⏳ Seu carrinho foi encerrado por inatividade. Pode abrir um novo quando quiser 🙂"
            else:
                msg = "🛑 Sua compra foi cancelada. Estamos à disposição se precisar de ajuda."
            await user.send(msg)
        except Exception:
            await log_action(f"⚠️ Falha ao enviar DM para <@{o.user_id}> ao fechar o carrinho ({reason}).")

    # Apaga thread/canal
    if ch:
        with contextlib.suppress(Exception):
            await ch.delete(reason=reason)

    await log_action(f"🔴 Carrinho fechado • Pedido #{order_id} • Motivo: {reason}")

def cart_embed(o: Order, title: str = "🧾 Revisão do Pedido") -> discord.Embed:
    total = order_total(o.items)
    total_final = total_with_coupon(o)
    e = discord.Embed(
        title=f"{title} #{o.id}",
        description="Gerencie seu pedido abaixo. Você tem **60 min** de inatividade antes do encerramento automático.",
        color=PALETTE_GOLD
    )
    for it in o.items:
        e.add_field(
            name=f"• {it.product_id.split(':',2)[-1]}",
            value=f"Qtd: **{it.quantity}** • Unit: **{money(it.unit_price)}** • Subtotal: **{money(it.subtotal)}**",
            inline=False
        )
    e.add_field(name="Subtotal", value=money(total), inline=True)
    if o.coupon_pct > 0:
        e.add_field(name="Cupom", value=f"-{o.coupon_pct:.0f}%", inline=True)
        e.add_field(name="Total", value=f"**{money(total_final)}**", inline=True)
    else:
        e.add_field(name="Total", value=f"**{money(total)}**", inline=True)
    e.set_footer(text="Pagamentos Zenin • Azul & Verde • UX Modern")
    return e

class CartView(discord.ui.View):
    def __init__(self, order_id: str):
        super().__init__(timeout=None)
        self.order_id = order_id

    async def _touch(self, interaction: discord.Interaction) -> Optional[Order]:
        o = ORDERS.get(self.order_id)
        if not o:
            await ephemeral_deleteable(interaction, "Pedido não encontrado.")
            return None
        if o.user_id != interaction.user.id and not ensure_admin(interaction):
            await ephemeral_deleteable(interaction, "Você não pode operar este carrinho.")
            return None
        o.last_touch_ts = time.time()
        return o

    @discord.ui.button(label="💳 Prosseguir com Pagamento", style=discord.ButtonStyle.success)
    async def go_payment(self, interaction: discord.Interaction, button: discord.ui.Button):
        o = await self._touch(interaction)
        if not o: return
        await ephemeral_deleteable(interaction, f"Use: **/pagamento_pix pedido_id:{self.order_id} modo:qr_code** (ou **copia_e_cola**).")

    @discord.ui.button(label="✏️ Editar Quantidade", style=discord.ButtonStyle.primary)
    async def edit_qty(self, interaction: discord.Interaction, button: discord.ui.Button):
        o = await self._touch(interaction)
        if not o: return
        item = o.items[0]
        await interaction.response.send_modal(EditQtyModal(self.order_id, item.product_id, item.quantity))

    @discord.ui.button(label="🏷️ Usar Cupom", style=discord.ButtonStyle.secondary)
    async def apply_coupon(self, interaction: discord.Interaction, button: discord.ui.Button):
        o = await self._touch(interaction)
        if not o: return
        await interaction.response.send_modal(CouponModal(self.order_id))

    @discord.ui.button(label="🗑️ Cancelar compra", style=discord.ButtonStyle.danger)
    async def cancel_cart(self, interaction: discord.Interaction, button: discord.ui.Button):
        o = await self._touch(interaction)
        if not o: return
        if o.status == "paid":
            await ephemeral_deleteable(interaction, "Este pedido já foi pago."); return

        # Responde imediatamente para evitar "Esta interação falhou"
        await interaction.response.send_message("Compra cancelada. Fechando o carrinho…", ephemeral=True)

        o.status = "cancelled"
        await notify_order_update(self.order_id, "🛑 Compra cancelada.")
        await close_cart(self.order_id, reason="Compra cancelada pelo usuário")

class EditQtyModal(discord.ui.Modal, title="Editar Quantidade"):
    def __init__(self, order_id: str, product_id: str, current_qty: int):
        super().__init__(timeout=300)
        self.order_id = order_id
        self.product_id = product_id
        self.q = discord.ui.TextInput(label="Nova quantidade", default=str(current_qty), max_length=4)
        self.add_item(self.q)

    async def on_submit(self, interaction: discord.Interaction):
        o = ORDERS.get(self.order_id)
        if not o or (o.user_id != interaction.user.id and not ensure_admin(interaction)):
            await ephemeral_deleteable(interaction, "Pedido não encontrado."); return
        try:
            q = int(str(self.q.value).strip());  assert q >= 1
        except Exception:
            await ephemeral_deleteable(interaction, "Quantidade inválida."); return
        for it in o.items:
            if it.product_id == self.product_id:
                it.quantity = q
                break
        o.last_touch_ts = time.time()
        await refresh_cart_channel(o)
        await ephemeral_deleteable(interaction, f"Quantidade atualizada para **{q}**.")

class CouponModal(discord.ui.Modal, title="Aplicar Cupom"):
    def __init__(self, order_id: str):
        super().__init__(timeout=300)
        self.order_id = order_id
        self.code = discord.ui.TextInput(label="Código do cupom", placeholder="Ex.: ZENIN5", max_length=20)
        self.add_item(self.code)

    async def on_submit(self, interaction: discord.Interaction):
        o = ORDERS.get(self.order_id)
        if not o or (o.user_id != interaction.user.id and not ensure_admin(interaction)):
            await ephemeral_deleteable(interaction, "Pedido não encontrado."); return
        code = str(self.code.value).strip().upper()
        if code == "ZENIN5":
            o.coupon_pct = 5.0
            await refresh_cart_channel(o)
            await ephemeral_deleteable(interaction, "Cupom aplicado! 🎉 5% de desconto.")
        else:
            await ephemeral_deleteable(interaction, "Cupom inválido ou expirado.")

async def refresh_cart_channel(o: Order):
    if not o.cart_channel_id:
        return
    ch = bot.get_channel(o.cart_channel_id)
    if not ch:
        return
    try:
        await ch.send(embed=cart_embed(o), view=CartView(o.id))
        msg = await ch.send("Use os botões acima para continuar sua compra.")
        await schedule_autodelete(msg)
    except Exception as e:
        log.error(f"[cart] refresh error: {e}")

# ===== Fluxo Buy: cria pedido + private thread =====
class BuyFromPanelView(discord.ui.View):
    def __init__(self, panel_name: str, product_name: str):
        super().__init__(timeout=90)
        self.panel_name = panel_name
        self.product_name = product_name

    @discord.ui.button(label="Comprar", style=discord.ButtonStyle.success, emoji="💳")
    async def buy(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = PANELS.get(self.panel_name)
        if not panel:
            await ephemeral_deleteable(interaction, "Painel não encontrado."); return
        prod = next((x for x in panel.products if x.name == self.product_name), None)
        if not prod:
            await ephemeral_deleteable(interaction, "Produto não encontrado."); return
        if prod.quantity <= 0:
            await ephemeral_deleteable(interaction, "Sem estoque deste item."); return

        o = Order(
            id=gen_order_id(), user_id=interaction.user.id,
            items=[OrderItem(product_id=f"panel:{panel.name}:{prod.name}", variation="Padrão", quantity=1, unit_price=prod.price)],
            status="created", payment_mode=PIX_MODE
        )
        ORDERS[o.id] = o

        # cria private thread no mesmo canal
        cart_space = await create_private_cart_space(interaction, o)
        await cart_space.send(embed=discord.Embed(
            title="🎉 Carrinho criado com sucesso!",
            description=(f"Olá {interaction.user.mention}! Aqui você gerencia seu pedido com **privacidade**.\n"
                         f"**Produto inicial:** {prod.name} • **Qtd:** 1 • **Preço:** {money(prod.price)}\n\n"
                         f"Use os botões abaixo para seguir com sua compra."),
            color=PALETTE_BLUE
        ))
        await refresh_cart_channel(o)

        # efêmero de confirmação
        await ephemeral_deleteable(interaction, f"Seu carrinho foi criado: <#{o.cart_channel_id}>")

    @discord.ui.button(label="Cancelar", style=discord.ButtonStyle.secondary, emoji="🛑")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await ephemeral_deleteable(interaction, "Operação cancelada.")

# ===== Pagamento / Atualizações =====
async def mark_paid_and_notify(order_id: str, reason: str = "gateway"):
    o = ORDERS.get(order_id)
    if not o or o.status == "paid":
        return

    # baixa estoque em painéis
    for it in o.items:
        if it.product_id.startswith("panel:"):
            _, panel_name, prod_name = it.product_id.split(":", 2)
            panel = PANELS.get(panel_name)
            if panel:
                prod = next((x for x in panel.products if x.name == prod_name), None)
                if prod:
                    prod.quantity = max(0, prod.quantity - it.quantity)
                    await refresh_panel_message(panel)

    o.status = "paid"
    await notify_order_update(order_id, f"✅ Pagamento aprovado ({reason}).")
    await log_action(f"💰 Pedido #{order_id} pago ({reason}).")

    # DM carinhosa
    user = bot.get_user(o.user_id)
    if user:
        try:
            await user.send(
                "💚 Muito obrigado pela sua compra! Você é incrível por confiar na nossa loja 🙏\n"
                "Esperamos que volte em breve! Se puder, deixe sua avaliação — isso ajuda demais nosso crescimento ✨"
            )
        except Exception:
            await log_action(f"⚠️ Não consegui enviar DM de agradecimento para <@{o.user_id}>.")

    # fechar thread
    await close_cart(order_id, reason="Compra concluída")

async def notify_order_update(order_id: str, text: str):
    o = ORDERS.get(order_id)
    if o and o.cart_channel_id:
        ch = bot.get_channel(o.cart_channel_id)
        if ch:
            with contextlib.suppress(Exception):
                m = await ch.send(text)
                await schedule_autodelete(m)

@tasks.loop(seconds=10)
async def poll_payments():
    for o in [x for x in ORDERS.values() if x.status == "awaiting_payment" and x.mp_payment_id]:
        try:
            st = mp_get_status(o.mp_payment_id)
            if st == "approved":
                await mark_paid_and_notify(o.id, reason="polling")
            elif st in {"rejected","cancelled"}:
                o.status = "cancelled"
                await notify_order_update(o.id, f"❌ Pagamento **{st}**.")
                await close_cart(o.id, reason="Compra cancelada (gateway)")
        except Exception as e:
            log.error(f"[poll] erro: {e}")

@tasks.loop(seconds=60)
async def carts_timeout_watchdog():
    now = time.time()
    for o in list(ORDERS.values()):
        if o.status in {"paid","cancelled","expired"}:
            continue
        if o.cart_channel_id and (now - o.last_touch_ts) >= CART_TIMEOUT_MINUTES * 60:
            o.status = "expired"
            await notify_order_update(o.id, "⏳ Carrinho encerrado por inatividade.")
            await log_action(f"⏳ Timeout do carrinho • Pedido #{o.id}")
            await close_cart(o.id, reason="Tempo expirado")

# ===== Comandos =====
@tree.command(name="pagamento_pix", description="Gerar PIX do pedido (QR ou cópia-e-cola)", guild=discord.Object(id=GUILD_ID_DEV) if GUILD_ID_DEV else None)
@app_commands.describe(pedido_id="ID do pedido", modo="qr_code ou copia_e_cola")
@app_commands.choices(modo=[app_commands.Choice(name="qr_code", value="qr_code"), app_commands.Choice(name="copia_e_cola", value="copia_e_cola")])
async def pagamento_pix(interaction: discord.Interaction, pedido_id: str, modo: app_commands.Choice[str]):
    o = ORDERS.get(pedido_id)
    if not o or (o.user_id != interaction.user.id and not ensure_admin(interaction)):
        await ephemeral_deleteable(interaction, "Pedido não encontrado ou não pertence a você."); return
    if o.status == "paid":
        await ephemeral_deleteable(interaction, "Este pedido já está pago. ✅"); return

    total = total_with_coupon(o)
    o.last_touch_ts = time.time()
    await interaction.response.defer(ephemeral=True, thinking=True)

    try:
        if PIX_MODE == "dynamic":
            if not MP_ACCESS_TOKEN:
                await interaction.followup.send("❌ MP_ACCESS_TOKEN não configurado para PIX dinâmico.", ephemeral=True); return
            external_ref = f"ZENIN-{o.id}"
            pid, copia, qr_png = mp_create_pix_payment(total, external_reference=external_ref, description=f"Pedido {o.id}")
            o.mp_payment_id = pid; o.mp_external_ref = external_ref; o.status = "awaiting_payment"
            o.pix_copy_code = copia; o.pix_qr_png = qr_png; PAYMENT_TO_ORDER[pid] = o.id

            file = discord.File(io.BytesIO(qr_png), filename=f"pix_{o.id}.png")
            emb = discord.Embed(title="💳 PIX Dinâmico (Mercado Pago)", description=f"**Pedido**: `{o.id}`\n**Total**: {money(total)}", color=PALETTE_BLUE)
            if modo.value == "qr_code": emb.set_image(url=f"attachment://pix_{o.id}.png")
            emb.add_field(name="Copia e cola", value=f"```{copia}```", inline=False)
            emb.set_footer(text="O status será atualizado automaticamente (polling/webhook).")
            await interaction.followup.send(embed=emb, file=file, ephemeral=True)
            await notify_order_update(o.id, "🔄 Aguardando pagamento PIX…")

        else:
            if not PIX_STATIC_KEY:
                await interaction.followup.send("❌ PIX_STATIC_KEY não configurada para modo estático.", ephemeral=True); return
            txid = f"ZENIN{o.id.replace('-', '')[:25]}"
            brcode = build_pix_static_brcode(PIX_STATIC_KEY, PIX_RECEIVER_NAME, PIX_CITY, total, PIX_DESCRIPTION, txid=txid)
            png = qrcode_png_from_text(brcode)
            o.pix_copy_code = brcode; o.pix_qr_png = png; o.status = "awaiting_payment"

            file = discord.File(io.BytesIO(png), filename=f"pix_{o.id}.png")
            emb = discord.Embed(title="💳 PIX Estático (Chave)", description=f"**Pedido**: `{o.id}`\n**Total**: {money(total)}\n**Status:** Aguardando comprovante (confirmação manual).", color=PALETTE_GREEN)
            if modo.value == "qr_code": emb.set_image(url=f"attachment://pix_{o.id}.png")
            emb.add_field(name="Copia e cola", value=f"```{brcode}```", inline=False)
            emb.set_footer(text="Após o pagamento, um admin poderá confirmar manualmente.")
            await interaction.followup.send(embed=emb, file=file, ephemeral=True)
            await notify_order_update(o.id, "📎 PIX gerado (modo estático). Um admin confirmará após o comprovante.")
    except Exception as e:
        log.exception("Falha ao gerar pagamento PIX")
        await interaction.followup.send(f"❌ Erro ao gerar pagamento PIX: {e}", ephemeral=True)

# Admin
admin_group = app_commands.Group(name="admin", description="Comandos administrativos")

@admin_group.command(name="confirmar_pagamento", description="Confirmar manualmente pagamento (modo estático)")
async def confirmar_pagamento(interaction: discord.Interaction, pedido_id: str):
    if not ensure_admin(interaction):
        await ephemeral_deleteable(interaction, "Sem permissão."); return
    o = ORDERS.get(pedido_id)
    if not o:
        await ephemeral_deleteable(interaction, "Pedido não encontrado."); return
    if PIX_MODE != "static":
        await ephemeral_deleteable(interaction, "A confirmação manual só é usada no modo estático."); return
    await mark_paid_and_notify(pedido_id, reason="manual")
    await ephemeral_deleteable(interaction, "✅ Pagamento confirmado manualmente.")

@admin_group.command(name="configurar_pixmode", description="Alterar modo PIX em runtime (não persiste no .env)")
@app_commands.describe(modo="dynamic ou static")
async def configurar_pixmode(interaction: discord.Interaction, modo: str):
    if not ensure_admin(interaction):
        await ephemeral_deleteable(interaction, "Sem permissão."); return
    modo = modo.lower().strip()
    if modo not in {"dynamic","static"}:
        await ephemeral_deleteable(interaction, "Valor inválido. Use dynamic|static."); return
    global PIX_MODE; PIX_MODE = modo
    await ephemeral_deleteable(interaction, f"✅ PIX_MODE alterado para **{PIX_MODE}** (não persiste no .env).")

tree.add_command(admin_group, guild=discord.Object(id=GUILD_ID_DEV) if GUILD_ID_DEV else None)

# Painel
painel_group = app_commands.Group(name="painel", description="Gerenciar painéis de vendas")

class AddProductModal(discord.ui.Modal, title="Adicionar Produto ao Painel"):
    def __init__(self, painel_nome: str):
        super().__init__(timeout=300); self.painel_nome = painel_nome
        self.nome = discord.ui.TextInput(label="Nome do produto", placeholder="Ex: Nitro 1 mês", max_length=100)
        self.qtd  = discord.ui.TextInput(label="Quantidade", placeholder="Ex: 10", max_length=10)
        self.preco= discord.ui.TextInput(label="Preço (use ponto para decimal)", placeholder="Ex: 29.90", max_length=20)
        self.det  = discord.ui.TextInput(label="Detalhes (opcional)", style=discord.TextStyle.paragraph, required=False, max_length=300)
        self.add_item(self.nome); self.add_item(self.qtd); self.add_item(self.preco); self.add_item(self.det)

    async def on_submit(self, interaction: discord.Interaction):
        if not ensure_admin(interaction): await ephemeral_deleteable(interaction, "Sem permissão."); return
        panel = PANELS.get(self.painel_nome)
        if not panel: await ephemeral_deleteable(interaction, "Painel não encontrado."); return
        try:
            q = int(str(self.qtd.value).strip()); assert q >= 0
            p = float(str(self.preco.value).replace(",", ".").strip()); assert p >= 0
        except Exception:
            await ephemeral_deleteable(interaction, "Quantidade/Preço inválidos."); return
        name = str(self.nome.value).strip(); details = (str(self.det.value).strip() if self.det.value else "")
        existing = next((x for x in panel.products if x.name.lower()==name.lower()), None)
        if existing: existing.quantity=q; existing.price=p; existing.details=details
        else: panel.products.append(PanelProduct(name=name, quantity=q, price=p, details=details))
        await refresh_panel_message(panel)
        await ephemeral_deleteable(interaction, f"✅ Produto **{name}** adicionado/atualizado em **{panel.name}**.")

class EditProductModal(discord.ui.Modal, title="Editar Produto do Painel"):
    def __init__(self, painel_nome: str, produto_nome: str, preset: Optional[PanelProduct]):
        super().__init__(timeout=300); self.painel_nome=painel_nome; self.produto_nome=produto_nome
        self.nome = discord.ui.TextInput(label="Nome do produto", default=preset.name if preset else produto_nome, max_length=100)
        self.qtd  = discord.ui.TextInput(label="Quantidade", default=str(preset.quantity if preset else ""), max_length=10)
        self.preco= discord.ui.TextInput(label="Preço", default=str(preset.price if preset else ""), max_length=20)
        self.det  = discord.ui.TextInput(label="Detalhes (opcional)", style=discord.TextStyle.paragraph, required=False, default=(preset.details if preset else ""), max_length=300)
        self.add_item(self.nome); self.add_item(self.qtd); self.add_item(self.preco); self.add_item(self.det)

    async def on_submit(self, interaction: discord.Interaction):
        if not ensure_admin(interaction): await ephemeral_deleteable(interaction, "Sem permissão."); return
        panel = PANELS.get(self.painel_nome)
        if not panel: await ephemeral_deleteable(interaction, "Painel não encontrado."); return
        try:
            q = int(str(self.qtd.value).strip()); assert q >= 0
            p = float(str(self.preco.value).replace(",", ".").strip()); assert p >= 0
        except Exception:
            await ephemeral_deleteable(interaction, "Quantidade/Preço inválidos."); return
        new_name = str(self.nome.value).strip(); details = (str(self.det.value).strip() if self.det.value else "")
        idx = next((i for i,x in enumerate(panel.products) if x.name.lower()==self.produto_nome.lower()), None)
        if idx is None: await ephemeral_deleteable(interaction, "Produto não encontrado no painel."); return
        panel.products[idx] = PanelProduct(name=new_name, quantity=q, price=p, details=details)
        await refresh_panel_message(panel)
        await ephemeral_deleteable(interaction, f"✏️ Produto **{new_name}** atualizado em **{panel.name}**.")

vendas_group = app_commands.Group(name="vendas", description="Criação de painéis", parent=painel_group)

@vendas_group.command(name="criar", description="Criar painel (título/descrição) e já adicionar 1º produto; SELECT visível")
@app_commands.describe(
    nome="Nome curto do painel (sem espaços)",
    titulo="Título do painel",
    descricao="Descrição (use '-' para bullets com ✅)",
    imagem_url="URL da imagem (opcional)",
    entrega_automatica="true para ⚡ automática, false para 📦 manual"
)
async def painel_vendas_criar(
    interaction: discord.Interaction,
    nome: str,
    titulo: str,
    descricao: str,
    imagem_url: Optional[str] = None,
    entrega_automatica: Optional[bool] = True
):
    if not ensure_admin(interaction): await ephemeral_deleteable(interaction, "Sem permissão."); return
    nome_key = nome.strip()
    if " " in nome_key or len(nome_key) < 2: await ephemeral_deleteable(interaction, "nome deve ser curto e sem espaços."); return
    if nome_key.lower() in (n.lower() for n in PANELS.keys()): await ephemeral_deleteable(interaction, "Já existe um painel com esse nome."); return

    PENDING_PANEL_CREATION[interaction.user.id] = {
        "name": nome_key, "title": titulo.strip(), "description": descricao,
        "image_url": (imagem_url.strip() if imagem_url else None),
        "auto_delivery": bool(entrega_automatica), "channel_id": interaction.channel.id,
    }
    await interaction.response.send_modal(AddProductFirstModal(user_id=interaction.user.id))

class AddProductFirstModal(discord.ui.Modal, title="Adicionar 1º Produto ao Painel"):
    def __init__(self, user_id: int):
        super().__init__(timeout=300); self.user_id=user_id
        self.nome = discord.ui.TextInput(label="Nome do produto", placeholder="Ex: Nitro 1 mês", max_length=100)
        self.qtd  = discord.ui.TextInput(label="Quantidade", placeholder="Ex: 10", max_length=10)
        self.preco= discord.ui.TextInput(label="Preço (use ponto para decimal)", placeholder="Ex: 29.90", max_length=20)
        self.det  = discord.ui.TextInput(label="Detalhes (opcional)", style=discord.TextStyle.paragraph, required=False, max_length=300)
        self.add_item(self.nome); self.add_item(self.qtd); self.add_item(self.preco); self.add_item(self.det)

    async def on_submit(self, interaction: discord.Interaction):
        if not ensure_admin(interaction): await ephemeral_deleteable(interaction, "Sem permissão."); return
        pending = PENDING_PANEL_CREATION.get(self.user_id)
        if not pending: await ephemeral_deleteable(interaction, "Fluxo de criação expirou. Tente novamente."); return
        try:
            q = int(str(self.qtd.value).strip()); assert q >= 0
            p = float(str(self.preco.value).replace(",", ".").strip()); assert p >= 0
        except Exception:
            await ephemeral_deleteable(interaction, "Quantidade/Preço inválidos."); return

        panel = SalesPanel(
            name=pending["name"], title=pending["title"], description=pending["description"],
            image_url=pending["image_url"], auto_delivery=bool(pending["auto_delivery"]),
            channel_id=pending["channel_id"], created_by=interaction.user.id
        )
        panel.products.append(PanelProduct(
            name=str(self.nome.value).strip(), quantity=q, price=p,
            details=(str(self.det.value).strip() if self.det.value else "")
        ))
        PANELS[panel.name] = panel

        channel = bot.get_channel(panel.channel_id)
        msg = await channel.send(embed=render_panel_embed(panel), view=PanelOptionsView(panel))
        panel.message_id = msg.id
        with contextlib.suppress(Exception): del PENDING_PANEL_CREATION[self.user_id]
        await ephemeral_deleteable(interaction, f"✅ Painel **{panel.name}** criado. Use `/painel adicionar_produto painel:{panel.name}` para incluir mais opções.")

@painel_group.command(name="adicionar_produto", description="Adicionar produto a um painel")
@app_commands.describe(painel="Nome do painel")
async def painel_adicionar_produto(interaction: discord.Interaction, painel: str):
    if not ensure_admin(interaction): await ephemeral_deleteable(interaction, "Sem permissão."); return
    nome = painel.strip()
    if nome not in PANELS: await ephemeral_deleteable(interaction, "Painel não encontrado."); return
    await interaction.response.send_modal(AddProductModal(painel_nome=nome))

@painel_group.command(name="editar_produto", description="Editar produto de um painel")
@app_commands.describe(painel="Nome do painel", nome="Nome exato do produto")
async def painel_editar_produto(interaction: discord.Interaction, painel: str, nome: str):
    if not ensure_admin(interaction): await ephemeral_deleteable(interaction, "Sem permissão."); return
    pnl = PANELS.get(painel.strip())
    if not pnl: await ephemeral_deleteable(interaction, "Painel não encontrado."); return
    prod = next((x for x in pnl.products if x.name.lower()==nome.strip().lower()), None)
    if not prod: await ephemeral_deleteable(interaction, "Produto não encontrado no painel."); return
    await interaction.response.send_modal(EditProductModal(painel_nome=pnl.name, produto_nome=prod.name, preset=prod))

tree.add_command(painel_group, guild=discord.Object(id=GUILD_ID_DEV) if GUILD_ID_DEV else None)

# ===== Eventos =====
@bot.event
async def on_ready():
    try:
        if GUILD_ID_DEV:
            guild = discord.Object(id=GUILD_ID_DEV)
            synced = await tree.sync(guild=guild)
            log.info(f"Slash sincronizado na guild {GUILD_ID_DEV}: {len(synced)} comandos")
        if SYNC_GLOBAL:
            synced = await tree.sync()
            log.info(f"Slash global sincronizado: {len(synced)} comandos")
    except Exception as e:
        log.error(f"Erro ao sincronizar comandos: {e}")

    if LOG_CHANNEL_ID:
        ch = bot.get_channel(LOG_CHANNEL_ID)
        if ch:
            embed = discord.Embed(
                title="Pagamentos Zenin online ✅",
                description=f"Modo PIX: **{PIX_MODE.upper()}**\nCarrinho privado (private thread) ativo • Timeout: {CART_TIMEOUT_MINUTES}min",
                color=PALETTE_BLUE
            )
            if ENABLE_WEBHOOK and PUBLIC_BASE_URL:
                embed.add_field(name="Webhook", value=f"{PUBLIC_BASE_URL}/mp/webhook", inline=False)
            await ch.send(embed=embed)
    log.info("Pagamentos Zenin online ✅")

    poll_payments.start()
    carts_timeout_watchdog.start()
    sweep_messages.start()
    if ENABLE_WEBHOOK:
        run_webhook_server()

# ===== Execução =====
def main():
    if not DISCORD_TOKEN:
        log.error("DISCORD_TOKEN não definido no .env"); sys.exit(1)
    print(f"[boot] PIX_MODE={PIX_MODE} | CART_TIMEOUT={CART_TIMEOUT_MINUTES}m | MSG_TIMEOUT={MESSAGE_TIMEOUT_MINUTES}m")
    try:
        bot.run(DISCORD_TOKEN)
    except discord.errors.LoginFailure:
        print("\n[ERRO] 401 Unauthorized: Token inválido. Gere um **Bot Token** novo e atualize o .env.\n")
        sys.exit(1)
    except Exception as e:
        print(f"[ERRO] Falha ao executar o bot: {e}")
        raise

if __name__ == "__main__":
    main()