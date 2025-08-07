import os
import time
import json
import pandas as pd
import numpy as np
from datetime import datetime
from binance.client import Client
from dotenv import load_dotenv
import random
from ta.momentum import RSIIndicator

# ==============================
# CONFIGURAÇÕES
# ==============================
load_dotenv()
API_KEY = os.getenv("API_KEY")
API_SECRET = os.getenv("API_SECRET")
QUANTIDADE_USDT = float(os.getenv("QUANTIDADE_USDT", 11))
LIMITE_ORDENS_ATIVAS = int(os.getenv("LIMITE_ORDENS_ATIVAS", 10))
MARGEM_LUCRO = float(os.getenv("MARGEM_LUCRO", 0.005))
MODO_AGRESSIVO = os.getenv("MODO_AGRESSIVO", "False").lower() == "true"
TAXA_BINANCE = float(os.getenv("TAXA_BINANCE", 0.001))  # 0,1% padrão por operação

client = Client(API_KEY, API_SECRET)

PARES_FILE = "moedas.csv"
ORDENS_ATIVAS_FILE = "ordens_ativas.json"
HISTORICO_FILE = "historico.csv"

RSI_MIN_AGRESSIVO = 20
RSI_MAX_AGRESSIVO = 50


# ==============================
# FUNÇÕES AUXILIARES
# ==============================
def carregar_pares():
    df = pd.read_csv(PARES_FILE)
    pares = [p.strip().replace("/", "").upper() for p in df['par'] if isinstance(p, str)]
    simbolos_validos = {s['symbol'] for s in client.get_exchange_info()['symbols']}

    # Lista de stablecoins a bloquear
    stablecoins = ['USDT', 'BUSD', 'USDC', 'TUSD', 'DAI', 'FDUSD']

    # Filtra apenas pares válidos e que não sejam stablecoins (ex: USDCUSDT, DAIUSDT)
    pares_filtrados = []
    for par in pares:
        if par not in simbolos_validos:
            continue
        if any(stable in par[:len(stable)] for stable in stablecoins):  # Stable como moeda base
            continue
        if any(stable in par[-len(stable):] and par.replace(stable, "") in stablecoins for stable in stablecoins):
            continue
        pares_filtrados.append(par)

    return pares_filtrados


def obter_lote_minimo(symbol):
    info = client.get_symbol_info(symbol)
    for f in info['filters']:
        if f['filterType'] == 'LOT_SIZE':
            return float(f['stepSize']), float(f['minQty'])
    return 0.01, 0.01

def obter_min_notional(symbol):
    info = client.get_symbol_info(symbol)
    for f in info['filters']:
        if f['filterType'] == 'MIN_NOTIONAL':
            return float(f['notional'])
    return 10.0

def formatar_quantidade(valor, step):
    precisao = int(round(-np.log10(step)))
    return float(f"{valor:.{precisao}f}")

def salvar_ordens_ativas(ordens):
    with open(ORDENS_ATIVAS_FILE, 'w') as f:
        json.dump(ordens, f, indent=4)

def carregar_ordens_ativas():
    if os.path.exists(ORDENS_ATIVAS_FILE):
        try:
            with open(ORDENS_ATIVAS_FILE, 'r') as f:
                conteudo = f.read().strip()
                if not conteudo:
                    return {}
                return json.loads(conteudo)
        except json.JSONDecodeError:
            print("⚠️ Arquivo de ordens corrompido. Criando novo.")
            return {}
    return {}

def salvar_historico(par, preco_compra, preco_venda, quantidade, lucro_liquido):
    df = pd.DataFrame([[par, preco_compra, preco_venda, quantidade, lucro_liquido, datetime.now()]],
                      columns=['par', 'preco_compra', 'preco_venda', 'quantidade', 'lucro_liquido_pct', 'data'])
    if os.path.exists(HISTORICO_FILE):
        df.to_csv(HISTORICO_FILE, mode='a', header=False, index=False)
    else:
        df.to_csv(HISTORICO_FILE, index=False)

def calcular_rsi(par):
    try:
        klines = client.get_klines(symbol=par, interval=Client.KLINE_INTERVAL_15MINUTE, limit=100)
        closes = [float(k[4]) for k in klines]
        if len(closes) >= 14:
            rsi = RSIIndicator(pd.Series(closes)).rsi().iloc[-1]
            return rsi
    except:
        pass
    return None

def obter_saldo(par):
    asset = par.replace("USDT", "")
    saldo = client.get_asset_balance(asset=asset)
    return float(saldo['free']) if saldo else 0.0

def comprar_ativo(par):
    try:
        step, min_qty = obter_lote_minimo(par)
        min_notional = obter_min_notional(par)
        preco = float(client.get_symbol_ticker(symbol=par)['price'])
        quantidade = QUANTIDADE_USDT / preco
        quantidade = formatar_quantidade(quantidade, step)

        if quantidade < min_qty or quantidade * preco < min_notional:
            raise Exception(f"Quantidade mínima não atendida para {par}")

        ordem = client.order_market_buy(
            symbol=par,
            quoteOrderQty=QUANTIDADE_USDT
        )

        fills = ordem.get('fills', [])
        if not fills:
            raise Exception(f"Ordem retornada sem preenchimento (fills) para {par}: {ordem}")

        preco_compra = float(fills[0]['price'])
        print(f"✅ Compra realizada: {par} - Preço: {preco_compra:.4f} - Quantidade: {quantidade}")

        return par, preco_compra, quantidade

    except Exception as e:
        print(f"Erro ao executar compra para {par}: {e}")
        return None

def verificar_venda(par, info):
    try:
        preco_atual = float(client.get_symbol_ticker(symbol=par)['price'])
        if preco_atual <= 0:
            print(f"⚠️ Preço inválido para {par}. Pulando.")
            return False
        preco_compra = info['preco_compra']
        if preco_compra <= 0:
            print(f"⚠️ Preço de compra inválido para {par}. Pulando.")
            return False
        quantidade = info['quantidade']

        # Verifica saldo real antes de vender
        saldo_disponivel = obter_saldo(par)
        quantidade = min(quantidade, saldo_disponivel)
        step, min_qty = obter_lote_minimo(par)
        quantidade = formatar_quantidade(quantidade, step)

        if quantidade < min_qty:
            print(f"⚠️ Quantidade disponível ({quantidade}) menor que minQty para {par}. Pulando venda.")
            return False

        # Calcula preço alvo com margem + taxas
        taxa_total = TAXA_BINANCE * 2  # compra + venda
        preco_alvo = preco_compra * (1 + MARGEM_LUCRO + taxa_total)

        print(f"🔍 {par} | Compra: {preco_compra:.4f} | Atual: {preco_atual:.4f} | Alvo: {preco_alvo:.4f}")

        if preco_atual >= preco_alvo:
            ordem = client.order_market_sell(
                symbol=par,
                quantity=quantidade
            )
            lucro_liquido = ((preco_atual - preco_compra) / preco_compra) - taxa_total
            print(f"✅ Venda executada para {par} a {preco_atual:.4f} | Lucro líquido: {lucro_liquido*100:.2f}%")
            salvar_historico(par, preco_compra, preco_atual, quantidade, lucro_liquido * 100)
            return True
    except Exception as e:
        print(f"Erro ao verificar venda para {par}: {e}")
    return False

# ... (mesmo código anterior até a função escolher_melhor_par)

def escolher_melhor_par(pares, ordens_ativas):
    melhor_par = None
    melhor_pontuacao = None  # Menor RSI é melhor

    for par in pares:
        if par in ordens_ativas:
            continue  # já comprado

        rsi = calcular_rsi(par)
        if rsi is None:
            continue

        # Compra padrão: RSI <= 30
        if rsi <= 30:
            if (melhor_pontuacao is None) or (rsi < melhor_pontuacao):
                melhor_pontuacao = rsi
                melhor_par = par

    return melhor_par

def escolher_par_agressivo(pares, ordens_ativas, rsi_min, rsi_max):
    for par in pares:
        if par in ordens_ativas:
            continue
        rsi = calcular_rsi(par)
        if rsi is None:
            continue
        if rsi_min <= rsi <= rsi_max:
            return par
    return None


# ==============================
# LOOP PRINCIPAL ATUALIZADO
# ==============================
ordens_ativas = carregar_ordens_ativas()

while True:
    pares = carregar_pares()

    # Verificar vendas primeiro
    pares_vendidos = []
    for par in list(ordens_ativas.keys()):
        if verificar_venda(par, ordens_ativas[par]):
            pares_vendidos.append(par)

    for par in pares_vendidos:
        del ordens_ativas[par]
    salvar_ordens_ativas(ordens_ativas)

    if len(ordens_ativas) < LIMITE_ORDENS_ATIVAS:
        melhor_par = escolher_melhor_par(pares, ordens_ativas)
        if melhor_par:
            resultado = comprar_ativo(melhor_par)
            if resultado:
                par, preco_compra, quantidade = resultado
                ordens_ativas[par] = {
                    'preco_compra': preco_compra,
                    'quantidade': quantidade
                }
                salvar_ordens_ativas(ordens_ativas)
        else:
            # Modo agressivo ativado
            if MODO_AGRESSIVO:
                print("⚠️ Nenhuma boa oportunidade na análise normal. Entrando em MODO AGRESSIVO...")
                par_agressivo = escolher_par_agressivo(pares, ordens_ativas, RSI_MIN_AGRESSIVO, RSI_MAX_AGRESSIVO)
                if par_agressivo:
                    resultado = comprar_ativo(par_agressivo)
                    if resultado:
                        par, preco_compra, quantidade = resultado
                        ordens_ativas[par] = {
                            'preco_compra': preco_compra,
                            'quantidade': quantidade
                        }
                        salvar_ordens_ativas(ordens_ativas)
                else:
                    print("⚠️ Nenhum par encontrado no modo agressivo.")
            else:
                print("Nenhuma boa oportunidade encontrada no momento.")
    else:
        print(f"Limite de ordens ativas ({LIMITE_ORDENS_ATIVAS}) atingido.")

    time.sleep(30)