"""
Categoria automática do bot do Telegram — funções PURAS (sem banco), pra
serem testadas isoladamente (ver tests/test_telegram_categoria.py).

sugerir_categoria(descricao, natureza, historico, categorias) decide SÓ com
o que é do próprio usuário — as categorias DELE e o histórico DELE (nenhuma
lista fixa de categorias "padrão"). Nesta ordem (a primeira que achar vence):
  1) HISTÓRICO EXATO: a última vez que você registrou essa mesma descrição,
     qual categoria usou? (é assim que o bot "aprende": escolheu uma vez, da
     próxima já vem certo)
  2) NOME DA SUA CATEGORIA na descrição: "gasolina posto" + sua categoria
     "Gasolina"
  3) PRIMEIRA PALAVRA no seu histórico: "mercado extra" → a categoria que
     você mais usou nos registros que começam com "mercado"
Nada bateu → None: o registro entra sem categoria e o botão pede pra escolher
(uma vez — a escolha vira histórico).
"""
import unicodedata
from collections import Counter


def norm(s) -> str:
    """minúsculas, sem acento, espaços simples."""
    s = unicodedata.normalize('NFD', str(s or ''))
    s = ''.join(c for c in s if unicodedata.category(c) != 'Mn')
    return ' '.join(s.lower().split())


_PARADAS = {'de', 'do', 'da', 'dos', 'das', 'no', 'na', 'nos', 'nas', 'em',
            'com', 'pra', 'para', 'pro', 'o', 'a', 'os', 'as', 'e', 'um', 'uma'}

# Só ENFEITE da mensagem: nomes comuns ganham um ícone; qualquer outro nome
# fica com 🏷. Não influencia em qual categoria o registro cai.
_EMOJI = [  # (raiz no nome da categoria, emoji) — a primeira que bater
    ('gasolin', '⛽'), ('combust', '⛽'), ('mercado',
                                         '🛒'), ('aliment', '🛒'), ('comida', '🛒'),
    ('restaur', '🍽'), ('transport', '🚗'), ('casa',
                                           '🏠'), ('morad', '🏠'), ('conta', '🏠'),
    ('saude', '💊'), ('farm', '💊'), ('lazer',
                                    '🎉'), ('assinat', '📺'), ('stream', '📺'),
    ('educ', '📚'), ('vestu', '👕'), ('roupa', '👕'), ('pet', '🐾'), ('viage', '✈️'),
    ('presente', '🎁'), ('salari', '💰'), ('rend',
                                         '📈'), ('invest', '📈'), ('ajuste', '⚖️'),
]


def emoji_categoria(nome_categoria, natureza: str = 'despesa') -> str:
    n = norm(nome_categoria)
    for raiz, em in _EMOJI:
        if raiz in n:
            return em
    return '💰' if natureza == 'receita' else ('🏷' if n else '💸')


def _palavras(descricao) -> list:
    return [p for p in norm(descricao).split() if p not in _PARADAS and len(p) >= 2]


def sugerir_categoria(descricao, natureza: str, historico: list, categorias: list):
    """
    descricao  : texto do registro ("mercado", "uber pra casa")
    natureza   : 'despesa' | 'receita'
    historico  : [{'descricao', 'id_categoria'}], do MAIS RECENTE pro mais antigo
    categorias : [{'id_categoria', 'dsc_categoria', 'tipo'}] do usuário
                 (tipo: 'despesa' | 'receita')
    → id_categoria ou None
    """
    desc = norm(descricao)
    if not desc:
        return None
    validas = {int(c['id_categoria']): c for c in categorias
               if c.get('tipo') == natureza and c.get('id_categoria') is not None}
    if not validas:
        return None
    hist = [h for h in historico
            if h.get('id_categoria') is not None and int(h['id_categoria']) in validas]

    # 1) mesma descrição — a vez mais recente manda
    for h in hist:
        if norm(h.get('descricao')) == desc:
            return int(h['id_categoria'])

    # 2) nome da categoria aparece na descrição (palavra inteira)
    palavras = _palavras(descricao)
    for cid, c in validas.items():
        nome = norm(c['dsc_categoria'])
        if nome and (nome in palavras or (' ' in nome and nome in desc)):
            return cid

    # 3) primeira palavra significativa → categoria mais usada com ela
    if palavras:
        primeira = palavras[0]
        cont = Counter(int(h['id_categoria']) for h in hist
                       if _palavras(h.get('descricao'))[:1] == [primeira])
        if cont:
            return cont.most_common(1)[0][0]

    return None


def ordenar_para_escolha(natureza: str, historico: list, categorias: list, atual=None, limite=6) -> list:
    """Categorias pro teclado de escolha: a atual primeiro, depois as mais
    usadas, depois o resto em ordem alfabética."""
    validas = [c for c in categorias if c.get('tipo') == natureza]
    uso = Counter(int(h['id_categoria'])
                  for h in historico if h.get('id_categoria') is not None)
    validas.sort(key=lambda c: (int(c['id_categoria']) != (atual or -1),
                                -uso.get(int(c['id_categoria']), 0),
                                norm(c['dsc_categoria'])))
    return validas[:limite]
