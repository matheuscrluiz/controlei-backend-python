"""
Executor do bot do Telegram: recebe a interpretação de uma mensagem e FAZ.

Responsabilidades:
  1) mapear chat_id -> usuário;
  2) resolver o DESTINO (conta / benefício) com aprendizado:
       - só tem um? usa;
       - a pessoa disse o nome? casa por aproximação;
       - já registrou essa descrição antes? repete o destino da última vez;
       - senão pergunta UMA vez com botões e aprende (o próprio registro
         seguinte vira o "histórico");
  3) executar via os facades que já existem (zero lógica financeira nova);
  4) responder curto, com o que aconteceu + [Desfazer] (+ orçamento quando
     há), e tratar os cliques (callback_query).

Sem IA. Tudo determinístico e auditável.
"""
import html
import json
import re
import unicodedata
from datetime import date, datetime

import pandas as pd

from ...util.controlei_telegram import (
    enviar_telegram, responder_callback, editar_mensagem, editar_botoes)
from ...util.controlei_telegram_categoria import (
    sugerir_categoria, emoji_categoria, ordenar_para_escolha)
from ...util.controlei_telegram_parser import interpretar, TEXTO_AJUDA
from ...util.exceptions import DAOException
from ..base import controlei_dao_base as base
from ..dao.controlei_conta_dao import ControleiContaDAO
from .controlei_conta_facade import ControleiContaFacade
from ..dao.controlei_derivados_dao import ControleiDerivadosDAO
from .controlei_lancamento_facade import ControleiLancamentoFacade
from .controlei_beneficio_facade import ControleiBeneficioFacade
from .controlei_compra_facade import ControleiCompraFacade


# ---------------------------------------------------------------- helpers
def _sem_acento(s: str) -> str:
    return ''.join(c for c in unicodedata.normalize('NFD', s or '')
                   if unicodedata.category(c) != 'Mn').lower()


def _brl(v) -> str:
    v = float(v or 0)
    s = f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {s}"


def _casa(nome_dito: str, candidatos: list, chave: str):
    """Match aproximado por nome: contém / é contido / mesmo início.
    Devolve o candidato ou None se ambíguo/sem match."""
    if not nome_dito:
        return None
    dito = _sem_acento(nome_dito).strip()
    hits = []
    for c in candidatos:
        nome = _sem_acento(str(c.get(chave) or ''))
        if not nome:
            continue
        if dito == nome or dito in nome or nome in dito or nome.startswith(dito):
            hits.append(c)
    return hits[0] if len(hits) == 1 else None


# ---------------------------------------------------------------- DAO de contexto
class _ContextoDAO(base.DAOBase):
    def __init__(self):
        super().__init__()

    def usuario_por_chat(self, chat_id: str):
        try:
            df = pd.read_sql(
                sql="""SELECT id_usuario, nome FROM usuario
                       WHERE telegram_chat_id = %(c)s AND notif_telegram_ativo""",
                con=self.get_connection(), params={'c': str(chat_id)})
            r = self.convert_dataframe_to_dict(df)
            return r[0] if r else None
        except DAOException as erro:
            raise DAOException(__file__, 'usuario_por_chat', erro)

    def get(self, chat_id: str):
        try:
            df = pd.read_sql(
                sql="SELECT * FROM telegram_contexto WHERE chat_id = %(c)s",
                con=self.get_connection(), params={'c': str(chat_id)})
            r = self.convert_dataframe_to_dict(df)
            return r[0] if r else None
        except DAOException as erro:
            raise DAOException(__file__, 'get', erro)

    def set_ultimo(self, chat_id, id_usuario, tipo, id_, resumo):
        try:
            self.execute_dml_command_parms("""
                INSERT INTO telegram_contexto
                    (chat_id, id_usuario, ultimo_tipo, ultimo_id, ultimo_resumo,
                     pendente, atualizado_em)
                VALUES (%(c)s, %(u)s, %(t)s, %(i)s, %(r)s, NULL, now())
                ON CONFLICT (chat_id) DO UPDATE SET
                    ultimo_tipo = EXCLUDED.ultimo_tipo,
                    ultimo_id = EXCLUDED.ultimo_id,
                    ultimo_resumo = EXCLUDED.ultimo_resumo,
                    pendente = NULL, atualizado_em = now()
            """, {'c': str(chat_id), 'u': id_usuario, 't': tipo, 'i': id_, 'r': resumo})
            self.database_commit()
        except DAOException as erro:
            raise DAOException(__file__, 'set_ultimo', erro)

    def set_pendente(self, chat_id, id_usuario, pendente: dict):
        try:
            self.execute_dml_command_parms("""
                INSERT INTO telegram_contexto (chat_id, id_usuario, pendente, atualizado_em)
                VALUES (%(c)s, %(u)s, %(p)s::jsonb, now())
                ON CONFLICT (chat_id) DO UPDATE SET
                    pendente = EXCLUDED.pendente, atualizado_em = now()
            """, {'c': str(chat_id), 'u': id_usuario, 'p': json.dumps(pendente, default=str)})
            self.database_commit()
        except DAOException as erro:
            raise DAOException(__file__, 'set_pendente', erro)

    def limpar_ultimo(self, chat_id):
        try:
            self.execute_dml_command_parms("""
                UPDATE telegram_contexto SET ultimo_tipo = NULL, ultimo_id = NULL,
                       ultimo_resumo = NULL WHERE chat_id = %(c)s
            """, {'c': str(chat_id)})
            self.database_commit()
        except DAOException as erro:
            raise DAOException(__file__, 'limpar_ultimo', erro)

    # aprendizado: onde essa descrição caiu da última vez?
    def destino_anterior(self, id_usuario: int, descricao: str):
        try:
            # Sem depender da extensão unaccent: busca as descrições recentes
            # do usuário e compara normalizado (sem acento) no Python.
            df = pd.read_sql(sql="""
                SELECT l.id_conta, l.descricao
                FROM lancamento l
                JOIN conta co ON co.id_conta = l.id_conta
                WHERE co.id_usuario = %(u)s
                  AND l.natureza IN ('receita','despesa')
                  AND l.descricao IS NOT NULL
                ORDER BY l.data DESC, l.id_lancamento DESC
                LIMIT 300
            """, con=self.get_connection(), params={'u': id_usuario})
            alvo = _sem_acento(descricao).strip()
            for r in self.convert_dataframe_to_dict(df):
                if _sem_acento(r.get('descricao') or '').strip() == alvo:
                    return int(r['id_conta'])
            return None
        except Exception:
            # sem extensão unaccent ou outro erro: sem aprendizado, sem quebrar
            return None

    def gasto_categoria_mes(self, id_usuario: int, id_categoria):
        """Pro rodapé de orçamento na resposta (opcional)."""
        if not id_categoria:
            return None
        try:
            df = pd.read_sql(sql="""
                SELECT o.valor_teto,
                       COALESCE((SELECT SUM(ABS(l.valor)) FROM lancamento l
                                 JOIN conta co ON co.id_conta = l.id_conta
                                 WHERE co.id_usuario = %(u)s AND l.natureza='despesa'
                                   AND l.status='efetivado' AND l.id_categoria = %(cat)s
                                   AND date_trunc('month', l.data) = date_trunc('month', CURRENT_DATE)),0)
                     + COALESCE((SELECT SUM(cp.valor_total) FROM compra cp
                                 JOIN cartao ca ON ca.id_cartao = cp.id_cartao
                                 JOIN conta co2 ON co2.id_conta = ca.id_conta
                                 WHERE co2.id_usuario = %(u)s AND cp.cancelada = false
                                   AND cp.id_categoria = %(cat)s
                                   AND date_trunc('month', cp.data_compra) = date_trunc('month', CURRENT_DATE)),0)
                       AS gasto
                FROM orcamento o
                WHERE o.id_usuario = %(u)s AND o.id_categoria = %(cat)s
                  AND (o.competencia IS NULL
                       OR o.competencia = date_trunc('month', CURRENT_DATE)::date)
                ORDER BY o.competencia DESC NULLS LAST LIMIT 1
            """, con=self.get_connection(), params={'u': id_usuario, 'cat': id_categoria})
            r = self.convert_dataframe_to_dict(df)
            return r[0] if r else None
        except Exception:
            return None

    # ---------- etapa 1: categoria automática + edição no lugar ----------

    def _linhas(self, sql, params):
        r = self.convert_dataframe_to_dict(pd.read_sql(
            sql=sql, con=self.get_connection(), params=params))
        if r is None:
            return []
        return r if isinstance(r, list) else [r]

    def categorias(self, id_usuario: int) -> list:
        """Categorias do usuário com o tipo normalizado (despesa | receita)."""
        return self._linhas("""
            SELECT c.id_categoria, c.dsc_categoria,
                   CASE WHEN lower(t.dsc_tipo_categoria) LIKE 'rec%%' THEN 'receita'
                        ELSE 'despesa' END AS tipo
            FROM categoria c
            JOIN tipo_categoria t ON t.id_tipo_categoria = c.id_tipo_categoria
            WHERE c.id_usuario = %(u)s
            ORDER BY c.dsc_categoria
        """, {'u': id_usuario})

    def historico(self, id_usuario: int) -> list:
        """Últimos registros com descrição (mais recente primeiro) — base da
        categoria automática e da ordem das categorias na escolha."""
        return self._linhas("""
            SELECT descricao, id_categoria, natureza FROM (
                SELECT l.descricao, l.id_categoria, l.natureza, l.criado_em AS quando
                FROM lancamento l
                JOIN conta co ON co.id_conta = l.id_conta
                WHERE co.id_usuario = %(u)s AND l.natureza IN ('receita', 'despesa')
                  AND l.descricao IS NOT NULL
                UNION ALL
                SELECT cp.dsc_compra, cp.id_categoria, 'despesa', cp.criada_em
                FROM compra cp
                JOIN cartao ca ON ca.id_cartao = cp.id_cartao
                JOIN conta co ON co.id_conta = ca.id_conta
                WHERE co.id_usuario = %(u)s AND cp.cancelada = false
            ) x
            ORDER BY quando DESC
            LIMIT 400
        """, {'u': id_usuario})

    def criar_categoria(self, id_usuario: int, nome: str, natureza: str):
        id_cat = self.execute_dml_command_parms("""
            INSERT INTO categoria (id_usuario, id_tipo_categoria, dsc_categoria)
            SELECT %(u)s, t.id_tipo_categoria, %(n)s
            FROM tipo_categoria t
            WHERE lower(t.dsc_tipo_categoria) LIKE %(p)s
            ORDER BY t.id_tipo_categoria
            LIMIT 1
            RETURNING id_categoria
        """, {'u': id_usuario, 'n': nome, 'p': 'rec%' if natureza == 'receita' else 'desp%'})
        self.database_commit()
        return id_cat

    def lancamento(self, id_lancamento: int, id_usuario: int):
        """O lançamento SÓ se for do usuário (botões levam o id no callback)."""
        r = self._linhas("""
            SELECT l.id_lancamento, l.id_conta, l.id_categoria, l.id_cartao,
                   l.id_transferencia, l.natureza, l.valor, l.data, l.descricao,
                   co.apelido, cat.dsc_categoria
            FROM lancamento l
            JOIN conta co ON co.id_conta = l.id_conta
            LEFT JOIN categoria cat ON cat.id_categoria = l.id_categoria
            WHERE l.id_lancamento = %(i)s AND co.id_usuario = %(u)s
        """, {'i': id_lancamento, 'u': id_usuario})
        return r[0] if r else None

    def compra(self, id_compra: int, id_usuario: int):
        """A compra SÓ se for do usuário, com a fatura da 1ª parcela e o total
        dessa fatura (pra mostrar o impacto)."""
        r = self._linhas("""
            SELECT cp.id_compra, cp.id_cartao, cp.id_categoria, cp.dsc_compra,
                   cp.valor_total, cp.data_compra, cp.num_parcelas, cp.cancelada,
                   ca.apelido AS cartao, ca.ultimos4, ca.id_conta,
                   cat.dsc_categoria,
                   f.competencia,
                   COALESCE((SELECT SUM(p2.valor_parcela) FROM parcela p2
                             JOIN compra c2 ON c2.id_compra = p2.id_compra
                             WHERE p2.id_fatura = f.id_fatura AND c2.cancelada = false), 0)
                 + COALESCE((SELECT SUM(fi.valor) FROM fatura_item fi
                             WHERE fi.id_fatura = f.id_fatura), 0) AS total_fatura
            FROM compra cp
            JOIN cartao ca ON ca.id_cartao = cp.id_cartao
            JOIN conta co ON co.id_conta = ca.id_conta
            LEFT JOIN categoria cat ON cat.id_categoria = cp.id_categoria
            LEFT JOIN LATERAL (
                SELECT fa.id_fatura, fa.competencia FROM parcela p
                JOIN fatura fa ON fa.id_fatura = p.id_fatura
                WHERE p.id_compra = cp.id_compra ORDER BY p.numero LIMIT 1
            ) f ON true
            WHERE cp.id_compra = %(i)s AND co.id_usuario = %(u)s
        """, {'i': id_compra, 'u': id_usuario})
        return r[0] if r else None

    def cartoes_credito(self, id_usuario: int) -> list:
        return self._linhas("""
            SELECT ca.id_cartao, ca.apelido, ca.ultimos4, ca.id_conta
            FROM cartao ca
            JOIN conta co ON co.id_conta = ca.id_conta
            WHERE co.id_usuario = %(u)s AND ca.funcao IN ('credito', 'multiplo')
              AND ca.dia_fechamento IS NOT NULL
            ORDER BY ca.apelido
        """, {'u': id_usuario})

    def categoria_no_mes(self, id_usuario: int, id_categoria: int, ref):
        """Quanto foi gasto na categoria no MÊS DO REGISTRO (ref = data do
        registro; débito + crédito) e o teto do orçamento daquele mês.
        Antes usava o mês de HOJE: um gasto de 23/11 registrado em dezembro
        mostrava o total de dezembro."""
        r = self._linhas("""
            SELECT
              COALESCE((SELECT SUM(ABS(l.valor)) FROM lancamento l
                        JOIN conta co ON co.id_conta = l.id_conta
                        WHERE co.id_usuario = %(u)s AND l.natureza = 'despesa'
                          AND l.status = 'efetivado' AND l.id_categoria = %(c)s
                          AND date_trunc('month', l.data) = date_trunc('month', %(ref)s::date)), 0)
            + COALESCE((SELECT SUM(cp.valor_total) FROM compra cp
                        JOIN cartao ca ON ca.id_cartao = cp.id_cartao
                        JOIN conta co ON co.id_conta = ca.id_conta
                        WHERE co.id_usuario = %(u)s AND cp.cancelada = false
                          AND cp.id_categoria = %(c)s
                          AND date_trunc('month', cp.data_compra) = date_trunc('month', %(ref)s::date)), 0)
              AS gasto,
              (SELECT o.valor_teto FROM orcamento o
               WHERE o.id_usuario = %(u)s AND o.id_categoria = %(c)s
                 AND (o.competencia IS NULL
                      OR o.competencia = date_trunc('month', %(ref)s::date)::date)
               ORDER BY o.competencia DESC NULLS LAST LIMIT 1) AS teto
        """, {'u': id_usuario, 'c': id_categoria, 'ref': str(ref)[:10]})
        return r[0] if r else None


# ---------------------------------------------------------------- executor
class ControleiTelegramBot:

    def __init__(self):
        self.ctx = _ContextoDAO()
        self.conta_dao = ControleiContaDAO()
        self.deriv = ControleiDerivadosDAO()
        self.lanc = ControleiLancamentoFacade()
        self.ben = ControleiBeneficioFacade()
        self.conta_f = ControleiContaFacade()
        self.compra_f = ControleiCompraFacade()

    # ---------- entrada: mensagem de texto ----------
    def tratar_mensagem(self, chat_id: str, texto: str):
        usr = self.ctx.usuario_por_chat(chat_id)
        if not usr:
            enviar_telegram(chat_id,
                            "Não achei seu Controlei vinculado a este chat. "
                            "Vincule em <b>Meu perfil → Telegram</b> no app.")
            return

        id_usuario = int(usr['id_usuario'])

        # resposta ao "➕ Outra…": a mensagem é o nome da categoria. Se vier
        # número, a pessoa seguiu em frente (é um registro novo) → ignora.
        try:
            ctx = self.ctx.get(chat_id) or {}
            pend = ctx.get('pendente')
            if isinstance(pend, str):
                pend = json.loads(pend)
            if pend and pend.get('aguardando') == 'categoria':
                self.ctx.set_pendente(chat_id, id_usuario, {})
                if not re.search(r'\d', texto or ''):
                    if self._categoria_digitada(chat_id, id_usuario, pend, texto):
                        return
        except Exception:
            pass

        it = interpretar(texto)

        if it['intencao'] == 'ajuda':
            return enviar_telegram(chat_id, TEXTO_AJUDA)
        if it['intencao'] == 'consulta_saldo':
            return self._responder_saldo(chat_id, id_usuario)
        if it['intencao'] == 'consulta_gastos':
            return self._responder_gastos(chat_id, id_usuario)
        if it['intencao'] == 'conciliar':
            return self._conciliar(chat_id, id_usuario, it)
        if it['intencao'] == 'desconhecido':
            return enviar_telegram(chat_id,
                                   f"🤔 {it['erro'] or 'Não entendi.'}\n\n{TEXTO_AJUDA}")

        # "187,40" sozinho (sem descrição) e há recorrência variável aguardando
        # valor → é a resposta ao pedido "quanto veio?": confirma a pendência
        if (it['intencao'] == 'gasto' and not it.get('descricao')
                and not it.get('destino')):
            pend = self._pendentes_variaveis(id_usuario)
            if pend:
                return self._confirmar_pendente(chat_id, id_usuario, pend, float(it['valor']))

        if it['intencao'] in ('gasto', 'receita'):
            return self._registrar_conta(chat_id, id_usuario, it)
        if it['intencao'] in ('beneficio_gasto', 'beneficio_recarga'):
            return self._registrar_beneficio(chat_id, id_usuario, it)

    # ---------- entrada: clique em botão ----------
    def tratar_callback(self, chat_id: str, message_id: int, callback_id: str, data: str):
        usr = self.ctx.usuario_por_chat(chat_id)
        if not usr:
            return responder_callback(callback_id, "Chat não vinculado.")
        id_usuario = int(usr['id_usuario'])

        # ---- etapa 1: botões do registro (levam o id; só agem no que é seu) ----
        m = re.match(r'^(u|ec|oc|ek):([LC]):(\d+)$',
                     data) or re.match(r'^(cr):()(\d+)$', data)
        m2 = re.match(r'^(sc|sk):([LC]):(\d+):(\d+)$',
                      data) or re.match(r'^(cc):()(\d+):(\d+)$', data)
        if m or m2:
            try:
                if m:
                    acao, tipo, id_ = m.group(1), m.group(2), int(m.group(3))
                    if acao == 'u':
                        return self._desfazer_registro(chat_id, message_id, callback_id, id_usuario, tipo, id_)
                    responder_callback(callback_id)
                    if acao == 'ec':
                        ok = self._escolher_categoria(
                            chat_id, message_id, id_usuario, tipo, id_)
                    elif acao == 'oc':
                        self.ctx.set_pendente(chat_id, id_usuario,
                                              {'aguardando': 'categoria', 't': tipo, 'id': id_, 'mid': message_id})
                        ok = enviar_telegram(
                            chat_id, "Qual o nome da categoria? É só responder.")
                    elif acao == 'ek' and tipo == 'L':
                        ok = self._escolher_conta(
                            chat_id, message_id, id_usuario, id_)
                    elif acao == 'ek':
                        ok = self._escolher_cartao(
                            chat_id, message_id, id_usuario, 'sk:C', id_)
                    else:  # cr
                        ok = self._para_credito(
                            chat_id, message_id, id_usuario, id_)
                else:
                    acao, tipo, id_, alvo = m2.group(1), m2.group(
                        2), int(m2.group(3)), int(m2.group(4))
                    responder_callback(callback_id)
                    if acao == 'sc':
                        ok = self._aplicar_categoria(
                            chat_id, message_id, id_usuario, tipo, id_, alvo)
                    elif acao == 'sk' and tipo == 'L':
                        ok = self._aplicar_conta(
                            chat_id, message_id, id_usuario, id_, alvo)
                    elif acao == 'sk':
                        ok = self._aplicar_cartao(
                            chat_id, message_id, id_usuario, id_, alvo)
                    else:  # cc
                        ok = self._para_credito(
                            chat_id, message_id, id_usuario, id_, alvo)
                if ok is False:
                    enviar_telegram(
                        chat_id, "Esse registro já não existe ou não é seu.")
            except Exception:
                enviar_telegram(
                    chat_id, "⚠️ Não consegui fazer essa alteração. Tente pelo app.")
            return

        # undo (mensagens antigas, antes da etapa 1)
        if data == 'undo':
            return self._desfazer(chat_id, message_id, callback_id)

        # mudar conta: desfaz o último registro e reabre a escolha
        if data == 'mudar':
            ctx = self.ctx.get(chat_id) or {}
            if ctx.get('ultimo_tipo') != 'lancamento' or not ctx.get('ultimo_id'):
                return responder_callback(callback_id, "Nada pra mudar.")
            try:
                # recupera o lançamento pra reconstruir a pendência
                r = self.lanc.obter_lancamento(
                    id_lancamento=int(ctx['ultimo_id']))
                lanc = r[0] if r else None
            except Exception:
                lanc = None
            if not lanc:
                return responder_callback(callback_id, "Não achei o registro.")
            self.lanc.deletar_lancamento(int(ctx['ultimo_id']))
            self.ctx.limpar_ultimo(chat_id)
            pend = {
                'intencao': 'gasto' if lanc.get('natureza') == 'despesa' else 'receita',
                'valor': abs(float(lanc.get('valor') or 0)),
                'descricao': lanc.get('descricao') or '',
                'destino': None, 'data': str(lanc.get('data'))[:10],
            }
            self.ctx.set_pendente(chat_id, id_usuario, pend)
            contas = self._lista(
                self.conta_dao.get_conta(id_usuario=id_usuario))
            botoes = [
                [(c['apelido'], f"dest:conta:{int(c['id_conta'])}")] for c in contas[:6]]
            responder_callback(callback_id)
            editar_mensagem(chat_id, message_id,
                            f"↔ {_brl(pend['valor'])} · {pend['descricao']} — em qual conta?")
            return enviar_telegram(chat_id, "Escolha a conta <i>(vou lembrar pra próxima)</i>:", botoes)

        # conciliação: escolheu a conta → conc:<id_conta>
        m = re.match(r'^conc:(\d+)$', data)
        if m:
            ctx = self.ctx.get(chat_id) or {}
            pend = ctx.get('pendente')
            if isinstance(pend, str):
                try:
                    pend = json.loads(pend)
                except ValueError:
                    pend = None
            if not pend or pend.get('intencao') != 'conciliar':
                return responder_callback(callback_id, "Esse pedido já foi resolvido.")
            contas = self._lista(
                self.conta_dao.get_conta(id_usuario=id_usuario))
            c = next((x for x in contas if int(
                x['id_conta']) == int(m.group(1))), None)
            responder_callback(callback_id)
            self.ctx.set_pendente(chat_id, id_usuario, {})
            if c:
                self._executar_conciliacao(chat_id, id_usuario, int(c['id_conta']), c['apelido'],
                                           float(pend['valor']), message_id=message_id)
            return

        # confirmação de recorrência variável: conf:<id_lancamento>
        m = re.match(r'^conf:(\d+)$', data)
        if m:
            ctx = self.ctx.get(chat_id) or {}
            pend = ctx.get('pendente')
            if isinstance(pend, str):
                try:
                    pend = json.loads(pend)
                except ValueError:
                    pend = None
            valor = (pend or {}).get('confirmar_valor')
            if valor is None:
                return responder_callback(callback_id, "Esse pedido já foi resolvido.")
            self.lanc.confirmar_lancamento(int(m.group(1)), float(valor))
            self.ctx.set_pendente(chat_id, id_usuario, {})
            responder_callback(callback_id, "Confirmado.")
            return editar_mensagem(chat_id, message_id, f"✅ Confirmado: {_brl(valor)}")

        # escolha de destino: dest:conta:<id> | dest:ben:<id>
        m = re.match(r'^dest:(conta|ben):(\d+)$', data)
        if m:
            ctx = self.ctx.get(chat_id) or {}
            pend = ctx.get('pendente')
            if isinstance(pend, str):
                try:
                    pend = json.loads(pend)
                except ValueError:
                    pend = None
            if not pend:
                responder_callback(
                    callback_id, "Esse registro já foi resolvido.")
                return
            responder_callback(callback_id)
            pend['data'] = pend.get('data')
            if m.group(1) == 'conta':
                pend['_id_conta'] = int(m.group(2))
                self._registrar_conta(
                    chat_id, id_usuario, pend, message_id=message_id)
            else:
                pend['_id_beneficio'] = int(m.group(2))
                self._registrar_beneficio(
                    chat_id, id_usuario, pend, message_id=message_id)
            return

        responder_callback(callback_id)

    # ---------- recorrência variável aguardando valor ----------
    def _pendentes_variaveis(self, id_usuario):
        """Lançamentos 'previsto' com valor 0 (recorrência variável)."""
        try:
            todos = self.lanc.obter_lancamento(
                id_usuario=id_usuario, status='previsto')
            hoje = date.today()
            # só as que já chegaram no dia: o job gera o mês inteiro no dia
            # 1, mas "quanto veio?" só faz sentido depois da data
            return [l for l in (todos or [])
                    if abs(float(l.get('valor') or 0)) < 0.005
                    and datetime.strptime(str(l.get('data'))[:10], '%Y-%m-%d').date() <= hoje]
        except Exception:
            return []

    def _confirmar_pendente(self, chat_id, id_usuario, pend, valor: float):
        if len(pend) == 1:
            l = pend[0]
            self.lanc.confirmar_lancamento(int(l['id_lancamento']), valor)
            return enviar_telegram(chat_id,
                                   f"✅ <b>{l.get('descricao') or 'Conta fixa'}</b> confirmada: "
                                   f"{_brl(valor)}\n{l.get('apelido') or ''} · {str(l.get('data'))[:10]}")
        # várias aguardando: pergunta qual, guardando o valor
        self.ctx.set_pendente(chat_id, id_usuario, {'confirmar_valor': valor})
        botoes = [[(f"{l.get('descricao')} ({str(l.get('data'))[:10]})",
                    f"conf:{int(l['id_lancamento'])}")] for l in pend[:6]]
        return enviar_telegram(chat_id,
                               f"{_brl(valor)} é de qual conta fixa?", botoes)

    # ---------- conciliar saldo ("saldo nubank 1250,40") ----------
    def _conciliar(self, chat_id, id_usuario, it):
        contas = self._lista(self.conta_dao.get_conta(id_usuario=id_usuario))
        if not contas:
            return enviar_telegram(chat_id, "Você ainda não tem contas cadastradas.")
        if it.get('valor') is None:
            return enviar_telegram(chat_id, "Me diz o saldo. Ex.: <b>saldo nubank 1.250,40</b>")
        conta = _casa(it.get('destino'), contas,
                      'apelido') if it.get('destino') else None
        if not conta and len(contas) == 1:
            conta = contas[0]
        if not conta:
            self.ctx.set_pendente(chat_id, id_usuario, {
                                  **{k: v for k, v in it.items() if not k.startswith('_')}})
            botoes = [
                [(c['apelido'], f"conc:{int(c['id_conta'])}")] for c in contas[:6]]
            return enviar_telegram(chat_id, f"Saldo de {_brl(it['valor'])} é de qual conta?", botoes)
        return self._executar_conciliacao(chat_id, id_usuario, int(conta['id_conta']), conta['apelido'], float(it['valor']))

    def _executar_conciliacao(self, chat_id, id_usuario, id_conta, apelido, saldo, message_id=None):
        r = self.conta_f.conciliar_saldo(id_conta, saldo, id_usuario)
        diff = float(r.get('diferenca') or 0)
        if r.get('tipo') == 'igual':
            texto = f"✅ <b>{apelido}</b> já estava batendo: {_brl(saldo)}. Nada a ajustar."
        elif r.get('tipo') == 'rendimento':
            texto = (f"📈 <b>{apelido}</b> conferido: {_brl(saldo)}\n"
                     f"Rendimento de <b>{_brl(diff)}</b> registrado como receita.")
        elif diff > 0:
            texto = (f"✅ <b>{apelido}</b> conferido: {_brl(saldo)}\n"
                     f"Entrou <b>{_brl(diff)}</b> que não estava registrado — lancei como ajuste. "
                     f"Se souber o que foi, edite a descrição no extrato.")
        else:
            texto = (f"⚠️ <b>{apelido}</b> conferido: {_brl(saldo)}\n"
                     f"Saiu <b>{_brl(abs(diff))}</b> que não estava registrado (tarifa? pix?) — "
                     f"lancei como ajuste. Vale conferir no extrato do banco.")
        if r.get('id_lancamento'):
            self.ctx.set_ultimo(chat_id, id_usuario, 'lancamento', int(r['id_lancamento']),
                                f"{_brl(abs(diff))} · conciliação {apelido}")
            botoes = [[("↩ Desfazer", "undo")]]
        else:
            botoes = None
        if message_id:
            editar_mensagem(chat_id, message_id, texto)
            return True
        return enviar_telegram(chat_id, texto, botoes)

    # ---------- registrar em CONTA (gasto / receita) ----------
    def _registrar_conta(self, chat_id, id_usuario, it: dict, message_id=None):
        contas = self._lista(self.conta_dao.get_conta(id_usuario=id_usuario))
        if not contas:
            return enviar_telegram(chat_id, "Você ainda não tem contas cadastradas no Controlei.")

        id_conta = it.get('_id_conta')
        descricao = it.get('descricao') or ''

        if not id_conta:
            # 1) a pessoa disse o nome?
            if it.get('destino'):
                c = _casa(it['destino'], contas, 'apelido')
                if c:
                    id_conta = int(c['id_conta'])
                else:
                    # não é conta: era parte da descrição ("no mercado")
                    descricao = (descricao + ' ' + it['destino']).strip()
                    it['descricao'] = descricao
            # 2) só uma conta
            if not id_conta and len(contas) == 1:
                id_conta = int(contas[0]['id_conta'])
            # 3) aprendizado: repete a conta da ÚLTIMA vez com essa descrição.
            #    Como é sempre a mais recente, mudar de conta é só dizer o nome
            #    uma vez ("salário no nubank") — daí em diante vai pro Nubank.
            if not id_conta and descricao:
                id_conta = self.ctx.destino_anterior(id_usuario, descricao)
            # 4) pergunta com botões (uma vez; aprende no próximo)
            if not id_conta:
                try:
                    self.ctx.set_pendente(
                        chat_id, id_usuario,
                        {k: v for k, v in it.items() if not k.startswith('_')})
                    botoes = [[(c['apelido'], f"dest:conta:{int(c['id_conta'])}")]
                              for c in contas[:6]]
                    return enviar_telegram(chat_id,
                                           f"{_brl(it['valor'])} · <b>{descricao or 'Despesa'}</b>\n"
                                           f"Em qual conta? <i>(vou lembrar pra próxima)</i>", botoes)
                except Exception:
                    # sem a tabela de contexto não dá pra "perguntar e lembrar":
                    # usa a 1ª conta (melhor que travar; o usuário vê onde caiu)
                    id_conta = int(contas[0]['id_conta'])

        natureza = 'despesa' if it['intencao'] == 'gasto' else 'receita'
        dt = it.get('data')
        dt = dt if isinstance(dt, date) else datetime.strptime(
            str(dt)[:10], '%Y-%m-%d').date()

        # categoria automática: histórico → nome da categoria → palavra-chave
        id_categoria = None
        try:
            hist = [h for h in self.ctx.historico(
                id_usuario) if h.get('natureza') == natureza]
            id_categoria = sugerir_categoria(
                descricao, natureza, hist, self.ctx.categorias(id_usuario))
        except Exception:
            id_categoria = None  # sem sugestão não trava o registro

        id_lanc = self.lanc.criar_lancamento({
            'id_conta': id_conta,
            'natureza': natureza,
            'valor': float(it['valor']),
            'data': dt.isoformat(),
            'descricao': descricao or ('Despesa' if natureza == 'despesa' else 'Receita'),
            'id_categoria': id_categoria,
            'origem': 'telegram',
        })
        resumo = f"{_brl(it['valor'])} · {descricao or natureza.title()}"
        self._guardar_ultimo(chat_id, id_usuario,
                             'lancamento', id_lanc, resumo)

        r = self.ctx.lancamento(int(id_lanc), id_usuario)
        texto = self._texto_lancamento(id_usuario, r)
        botoes = self._botoes_lancamento(id_usuario, r)
        if message_id:  # veio da pergunta "em qual conta?": vira o registro
            return editar_mensagem(chat_id, message_id, texto, botoes)
        return enviar_telegram(chat_id, texto, botoes)

    # ================== etapa 1: mensagem do registro + edição no lugar ==================
    @staticmethod
    def _quando(d) -> str:
        d = d if isinstance(d, date) else datetime.strptime(
            str(d)[:10], '%Y-%m-%d').date()
        return 'hoje' if d == date.today() else d.strftime('%d/%m')

    @staticmethod
    def _cap(s: str) -> str:
        s = (s or '').strip()
        return s[:1].upper() + s[1:]

    def _texto_lancamento(self, id_usuario, r, nota: str = None) -> str:
        """🛒 <b>Mercado</b> · <b>R$ 45,00</b>
           Alimentação · Nubank (débito) · hoje
           <i>Alimentação no mês: R$ 412,00 de R$ 500,00</i>   (ou a nota da edição)"""
        desp = r['natureza'] == 'despesa'
        cat = r.get('dsc_categoria')
        desc = self._cap(r.get('descricao')) or (
            'Despesa' if desp else 'Receita')
        texto = (f"{emoji_categoria(cat, r['natureza'])} <b>{html.escape(desc)}</b> · "
                 f"<b>{_brl(abs(float(r['valor'])))}</b>\n"
                 f"{html.escape(cat or 'Sem categoria')} · {html.escape(r['apelido'])}"
                 f"{' (débito)' if desp else ''} · {self._quando(r['data'])}")
        if nota:
            return texto + "\n" + nota
        if desp and r.get('id_categoria'):
            g = self.ctx.categoria_no_mes(
                id_usuario, int(r['id_categoria']), r['data'])
            if g:
                teto = f" de {_brl(g['teto'])}" if g.get('teto') else ""
                d = str(r['data'])[:7]
                quando = 'no mês' if d == date.today().isoformat()[:7] else \
                    f"em {self._mes_fatura(d + '-01')}"
                texto += f"\n<i>{html.escape(cat)} {quando}: {_brl(g['gasto'])}{teto}</i>"
        return texto

    def _botoes_lancamento(self, id_usuario, r):
        i = int(r['id_lancamento'])
        cat = r.get('dsc_categoria')
        linha1 = [
            (f"🏷 {cat} ✎" if cat else "🏷 Escolher categoria", f"ec:L:{i}")]
        if len(self._lista(self.conta_dao.get_conta(id_usuario=id_usuario))) > 1:
            linha1.append((f"🏦 {r['apelido']} ✎", f"ek:L:{i}"))
        linha2 = []
        if r['natureza'] == 'despesa' and not r.get('id_transferencia') and self.ctx.cartoes_credito(id_usuario):
            linha2.append(("💳 Foi no crédito", f"cr:{i}"))
        linha2.append(("↩ Desfazer", f"u:L:{i}"))
        return [linha1, linha2]

    def _mes_fatura(self, competencia) -> str:
        if not competencia:
            return ''
        m = int(str(competencia)[5:7])
        return ['janeiro', 'fevereiro', 'março', 'abril', 'maio', 'junho', 'julho', 'agosto',
                'setembro', 'outubro', 'novembro', 'dezembro'][m - 1]

    def _texto_compra(self, c, nota: str = None) -> str:
        """💳 <b>Mercado</b> · <b>R$ 45,00</b>
           Alimentação · crédito Nubank ••4821 · fatura de dezembro
           <i>Fatura de dezembro: R$ 1.329,90</i>   (ou a nota da edição)"""
        cat = c.get('dsc_categoria')
        mes = self._mes_fatura(c.get('competencia'))
        cartao = f"{c['cartao']}{(' ••' + str(c['ultimos4'])) if c.get('ultimos4') else ''}"
        texto = (f"💳 <b>{html.escape(self._cap(c['dsc_compra']))}</b> · <b>{_brl(c['valor_total'])}</b>\n"
                 f"{html.escape(cat or 'Sem categoria')} · crédito {html.escape(cartao)}"
                 f"{(' · fatura de ' + mes) if mes else ''}")
        if nota:
            return texto + "\n" + nota
        if mes:
            texto += f"\n<i>Fatura de {mes}: {_brl(c['total_fatura'])}</i>"
        return texto

    def _botoes_compra(self, c):
        i = int(c['id_compra'])
        cat = c.get('dsc_categoria')
        cartao = f"{c['cartao']}{(' ••' + str(c['ultimos4'])) if c.get('ultimos4') else ''}"
        return [[(f"🏷 {cat} ✎" if cat else "🏷 Escolher categoria", f"ec:C:{i}"),
                 (f"💳 {cartao} ✎", f"ek:C:{i}")],
                [("↩ Desfazer", f"u:C:{i}")]]

    def _redesenhar(self, chat_id, message_id, id_usuario, tipo, id_, nota=None):
        """Edita a mensagem do registro no lugar, com os botões atualizados."""
        if tipo == 'L':
            r = self.ctx.lancamento(id_, id_usuario)
            if r:
                return editar_mensagem(chat_id, message_id,
                                       self._texto_lancamento(
                                           id_usuario, r, nota),
                                       self._botoes_lancamento(id_usuario, r))
        else:
            c = self.ctx.compra(id_, id_usuario)
            if c:
                return editar_mensagem(chat_id, message_id, self._texto_compra(c, nota),
                                       self._botoes_compra(c))

    # ---------- categoria ----------
    def _escolher_categoria(self, chat_id, message_id, id_usuario, tipo, id_):
        reg = self.ctx.lancamento(
            id_, id_usuario) if tipo == 'L' else self.ctx.compra(id_, id_usuario)
        if not reg:
            return False
        natureza = reg.get('natureza', 'despesa')
        hist = [h for h in self.ctx.historico(
            id_usuario) if h.get('natureza') == natureza]
        cats = ordenar_para_escolha(natureza, hist, self.ctx.categorias(id_usuario),
                                    atual=reg.get('id_categoria'))
        bts = [(f"{emoji_categoria(c['dsc_categoria'], natureza)} {c['dsc_categoria']}",
                f"sc:{tipo}:{id_}:{int(c['id_categoria'])}") for c in cats]
        linhas = [bts[k:k + 2] for k in range(0, len(bts), 2)]
        linhas.append([("➕ Outra…", f"oc:{tipo}:{id_}")])
        return editar_botoes(chat_id, message_id, linhas)

    def _aplicar_categoria(self, chat_id, message_id, id_usuario, tipo, id_, id_cat: int):
        if tipo == 'L':
            r = self.ctx.lancamento(id_, id_usuario)
            if not r:
                return False
            mesma = r.get('id_categoria') is not None and int(
                r['id_categoria']) == id_cat
            if not mesma:
                # TODOS os campos atuais vão junto: o UPDATE grava descrição e
                # categoria como recebe (mandar só um campo apagaria os outros)
                self.lanc.atualizar_lancamento({
                    'id_lancamento': id_, 'id_conta': r['id_conta'], 'id_categoria': id_cat,
                    'id_cartao': r.get('id_cartao'), 'natureza': r['natureza'],
                    'valor': abs(float(r['valor'])), 'data': str(r['data'])[:10],
                    'descricao': r.get('descricao'),
                })
        else:
            c = self.ctx.compra(id_, id_usuario)
            if not c:
                return False
            mesma = c.get('id_categoria') is not None and int(
                c['id_categoria']) == id_cat
            if not mesma:
                self.compra_f.atualizar_compra({'id_compra': id_, 'dsc_compra': c['dsc_compra'],
                                                'id_categoria': id_cat})
        nota = "✓ mantido" if mesma else "✓ categoria trocada"
        return self._redesenhar(chat_id, message_id, id_usuario, tipo, id_, nota)

    def _categoria_digitada(self, chat_id, id_usuario, pend, texto) -> bool:
        """Resposta ao "➕ Outra…": usa a categoria com esse nome ou cria."""
        nome = texto.strip()[:60]
        tipo, id_, mid = pend['t'], int(pend['id']), int(pend['mid'])
        reg = self.ctx.lancamento(
            id_, id_usuario) if tipo == 'L' else self.ctx.compra(id_, id_usuario)
        if not reg or not nome:
            return False
        natureza = reg.get('natureza', 'despesa')
        cats = [c for c in self.ctx.categorias(
            id_usuario) if c['tipo'] == natureza]
        existente = next((c for c in cats if _sem_acento(
            c['dsc_categoria']) == _sem_acento(nome)), None)
        if existente:
            id_cat = int(existente['id_categoria'])
        else:
            id_cat = int(self.ctx.criar_categoria(
                id_usuario, self._cap(nome), natureza))
            enviar_telegram(
                chat_id, f"🏷 Categoria <b>{html.escape(self._cap(nome))}</b> criada.")
        self._aplicar_categoria(chat_id, mid, id_usuario, tipo, id_, id_cat)
        return True

    # ---------- conta / cartão ----------
    def _escolher_conta(self, chat_id, message_id, id_usuario, id_):
        contas = self._lista(self.conta_dao.get_conta(id_usuario=id_usuario))
        bts = [(c['apelido'], f"sk:L:{id_}:{int(c['id_conta'])}")
               for c in contas[:8]]
        return editar_botoes(chat_id, message_id, [bts[k:k + 2] for k in range(0, len(bts), 2)])

    def _aplicar_conta(self, chat_id, message_id, id_usuario, id_, id_conta: int):
        r = self.ctx.lancamento(id_, id_usuario)
        contas = self._lista(self.conta_dao.get_conta(id_usuario=id_usuario))
        conta = next((c for c in contas if int(
            c['id_conta']) == id_conta), None)
        if not r or not conta:
            return False
        if int(r['id_conta']) == id_conta:
            return self._redesenhar(chat_id, message_id, id_usuario, 'L', id_, "✓ mantido")
        self.lanc.atualizar_lancamento({
            'id_lancamento': id_, 'id_conta': id_conta, 'id_categoria': r.get('id_categoria'),
            'id_cartao': None,  # a etiqueta de cartão de débito era da conta antiga
            'natureza': r['natureza'], 'valor': abs(float(r['valor'])),
            'data': str(r['data'])[:10], 'descricao': r.get('descricao'),
        })
        # a próxima vez com essa descrição já vai pra essa conta (destino_anterior)
        desc = (r.get('descricao') or '').strip()
        nota = (f"✓ conta trocada — da próxima vez “{html.escape(desc.lower())}” já vai pro "
                f"{html.escape(conta['apelido'])}") if desc else "✓ conta trocada"
        return self._redesenhar(chat_id, message_id, id_usuario, 'L', id_, nota)

    def _escolher_cartao(self, chat_id, message_id, id_usuario, prefixo, id_):
        """prefixo 'cc' (lançamento → crédito) ou 'sk:C' (trocar cartão da compra)."""
        bts = [(f"💳 {k['apelido']}{(' ••' + str(k['ultimos4'])) if k.get('ultimos4') else ''}",
                f"{prefixo}:{id_}:{int(k['id_cartao'])}") for k in self.ctx.cartoes_credito(id_usuario)[:8]]
        return editar_botoes(chat_id, message_id, [[b] for b in bts])

    def _para_credito(self, chat_id, message_id, id_usuario, id_lanc, id_cartao=None):
        """“Foi no crédito”: o gasto vira compra à vista no cartão (sai da
        conta, entra na fatura). Com mais de um cartão possível, pergunta."""
        r = self.ctx.lancamento(id_lanc, id_usuario)
        if not r or r['natureza'] != 'despesa' or r.get('id_transferencia'):
            return False
        cartoes = self.ctx.cartoes_credito(id_usuario)
        if id_cartao is None:
            da_conta = [k for k in cartoes if int(
                k['id_conta']) == int(r['id_conta'])]
            opcoes = da_conta if len(da_conta) == 1 else cartoes
            if len(opcoes) != 1:
                return self._escolher_cartao(chat_id, message_id, id_usuario, 'cc', id_lanc)
            id_cartao = int(opcoes[0]['id_cartao'])
        if not any(int(k['id_cartao']) == int(id_cartao) for k in cartoes):
            return False
        # cria a compra ANTES de apagar o lançamento: se falhar, nada se perde
        id_compra = self.compra_f.criar_compra({
            'id_cartao': int(id_cartao), 'dsc_compra': r.get('descricao') or 'Compra',
            'valor_total': abs(float(r['valor'])), 'num_parcelas': 1,
            'data_compra': str(r['data'])[:10], 'id_categoria': r.get('id_categoria'),
        })
        try:
            self.lanc.deletar_lancamento(int(id_lanc))
        except Exception:
            self.compra_f.deletar_compra(
                int(id_compra))  # desfaz a compra criada
            raise
        c = self.ctx.compra(int(id_compra), id_usuario)
        self._guardar_ultimo(chat_id, id_usuario, 'compra', int(id_compra),
                             f"{_brl(c['valor_total'])} · {c['dsc_compra']}")
        return editar_mensagem(chat_id, message_id, self._texto_compra(c), self._botoes_compra(c))

    def _aplicar_cartao(self, chat_id, message_id, id_usuario, id_compra, id_cartao: int):
        c = self.ctx.compra(id_compra, id_usuario)
        if not c or not any(int(k['id_cartao']) == id_cartao for k in self.ctx.cartoes_credito(id_usuario)):
            return False
        if int(c['id_cartao']) == id_cartao:
            return self._redesenhar(chat_id, message_id, id_usuario, 'C', id_compra, "✓ mantido")
        # trocar o cartão regera as parcelas na fatura certa do novo cartão
        self.compra_f.atualizar_compra({'id_compra': id_compra, 'id_cartao': id_cartao,
                                        'dsc_compra': c['dsc_compra'],
                                        'id_categoria': c.get('id_categoria')})
        return self._redesenhar(chat_id, message_id, id_usuario, 'C', id_compra, "✓ cartão trocado")

    # ---------- desfazer um registro específico ----------
    def _desfazer_registro(self, chat_id, message_id, callback_id, id_usuario, tipo, id_):
        if tipo == 'L':
            r = self.ctx.lancamento(id_, id_usuario)
            if not r:
                return responder_callback(callback_id, "Esse registro já não existe.")
            resumo = f"{self._cap(r.get('descricao')) or 'Registro'} · {_brl(abs(float(r['valor'])))}"
            self.lanc.deletar_lancamento(id_)
        else:
            c = self.ctx.compra(id_, id_usuario)
            if not c or c.get('cancelada'):
                return responder_callback(callback_id, "Esse registro já não existe.")
            resumo = f"{self._cap(c['dsc_compra'])} · {_brl(c['valor_total'])}"
            # fatura aberta: sai; já paga: vira crédito
            self.compra_f.cancelar_compra(id_)
        ctx = self.ctx.get(chat_id) or {}
        if ctx.get('ultimo_id') and int(ctx['ultimo_id']) == id_:
            self.ctx.limpar_ultimo(chat_id)
        responder_callback(callback_id, "Desfeito.")
        return editar_mensagem(chat_id, message_id, f"<s>{html.escape(resumo)}</s>\n↩ desfeito")

    # ---------- registrar em BENEFÍCIO (gasto / recarga) ----------
    def _registrar_beneficio(self, chat_id, id_usuario, it: dict, message_id=None):
        bens = self.ben.listar(id_usuario)
        if not bens:
            return enviar_telegram(chat_id,
                                   "Você ainda não tem benefícios. Cadastre em <b>Benefícios</b> no app.")

        id_ben = it.get('_id_beneficio')
        if not id_ben:
            if it.get('destino'):
                # casa pelo nome OU pelo tipo (va/vr/vt)
                b = _casa(it['destino'], bens, 'dsc_beneficio') or \
                    next((x for x in bens if _sem_acento(x.get('tipo', ''))
                         == _sem_acento(it['destino'])), None)
                if b:
                    id_ben = int(b['id_beneficio'])
            if not id_ben and len(bens) == 1:
                id_ben = int(bens[0]['id_beneficio'])
            if not id_ben:
                try:
                    self.ctx.set_pendente(
                        chat_id, id_usuario,
                        {k: v for k, v in it.items() if not k.startswith('_')})
                    botoes = [[(b['dsc_beneficio'], f"dest:ben:{int(b['id_beneficio'])}")]
                              for b in bens[:6]]
                    acao = 'Recarga' if it['intencao'] == 'beneficio_recarga' else 'Gasto'
                    return enviar_telegram(chat_id,
                                           f"{acao} de {_brl(it['valor'])}. Em qual benefício?", botoes)
                except Exception:
                    id_ben = int(bens[0]['id_beneficio'])

        tipo = 'recarga' if it['intencao'] == 'beneficio_recarga' else 'gasto'
        dt = it.get('data')
        dt = dt if isinstance(dt, date) else datetime.strptime(
            str(dt)[:10], '%Y-%m-%d').date()
        self.ben.movimentar({
            'id_beneficio': id_ben, 'tipo': tipo, 'valor': float(it['valor']),
            'data': dt.isoformat(), 'descricao': it.get('descricao') or None,
        })
        # id do movimento pra Desfazer: pega o mais recente do benefício
        ext = self.ben.extrato(id_ben, dt.isoformat())
        movs = ext.get('movimentos') or []
        id_mov = int(movs[0]['id_beneficio_mov']) if movs else None
        ben_nome = next((b['dsc_beneficio']
                        for b in bens if int(b['id_beneficio']) == id_ben), '')
        saldo = float(
            next((b['saldo'] for b in bens if int(b['id_beneficio']) == id_ben), 0) or 0)
        saldo_novo = saldo + \
            (float(it['valor']) if tipo == 'recarga' else -float(it['valor']))

        resumo = f"{_brl(it['valor'])} · {(it.get('descricao') or tipo.title())} ({ben_nome})"
        tem_undo = bool(id_mov) and self._guardar_ultimo(
            chat_id, id_usuario, 'beneficio_mov', id_mov, resumo)

        emoji = '🔋' if tipo == 'recarga' else '🏦'
        texto = (f"{emoji} <b>{tipo.title()} {_brl(it['valor'])}</b>"
                 f"{(' · ' + it['descricao']) if it.get('descricao') else ''}\n"
                 f"{ben_nome} · saldo agora <b>{_brl(saldo_novo)}</b>")
        botoes = [[("↩ Desfazer", "undo")]] if tem_undo else None
        if message_id:
            editar_mensagem(chat_id, message_id, texto)
            return enviar_telegram(chat_id, "✅ Registrado.", botoes)
        return enviar_telegram(chat_id, texto, botoes)

    def _guardar_ultimo(self, chat_id, id_usuario, tipo, id_, resumo) -> bool:
        """Guarda o último registro pro Desfazer. Se a tabela de contexto não
        existir (migração não rodou) NÃO derruba o registro — só desabilita
        o botão Desfazer nesta resposta."""
        try:
            self.ctx.set_ultimo(chat_id, id_usuario, tipo, id_, resumo)
            return True
        except Exception:
            return False

    # ---------- desfazer ----------
    def _desfazer(self, chat_id, message_id, callback_id):
        ctx = self.ctx.get(chat_id) or {}
        tipo, id_ = ctx.get('ultimo_tipo'), ctx.get('ultimo_id')
        if not tipo or not id_:
            return responder_callback(callback_id, "Nada pra desfazer.")
        try:
            if tipo == 'lancamento':
                self.lanc.deletar_lancamento(int(id_))
            elif tipo == 'beneficio_mov':
                self.ben.deletar_movimento(int(id_))
            elif tipo == 'compra':
                self.compra_f.cancelar_compra(int(id_))
            self.ctx.limpar_ultimo(chat_id)
            responder_callback(callback_id, "Desfeito.")
            editar_mensagem(chat_id, message_id,
                            f"↩ <s>{ctx.get('ultimo_resumo') or 'registro'}</s> — desfeito.")
        except Exception:
            responder_callback(callback_id, "Não consegui desfazer.")

    # ---------- consultas ----------
    def _responder_saldo(self, chat_id, id_usuario):
        saldos = self._lista(self.deriv.get_saldos_por_conta(id_usuario))
        patr = self._lista(self.deriv.get_patrimonio_usuario(id_usuario))
        patr = patr[0] if patr else {}
        linhas = [
            f"• {s['apelido']}: <b>{_brl(s['saldo'])}</b>" for s in saldos]
        bens = self.ben.listar(id_usuario)
        if bens:
            linhas.append("")
            linhas += [
                f"🏦 {b['dsc_beneficio']}: <b>{_brl(b['saldo'])}</b>" for b in bens]
        texto = ("💼 <b>Patrimônio: " + _brl(patr.get('patrimonio')) + "</b>\n"
                 + "\n".join(linhas))
        if patr.get('divida'):
            texto += f"\n\n💳 devendo {_brl(patr['divida'])} no cartão"
        return enviar_telegram(chat_id, texto)

    def _responder_gastos(self, chat_id, id_usuario):
        hoje = date.today()
        ini = hoje.replace(day=1).isoformat()
        cats = self._lista(self.deriv.get_despesas_por_categoria(
            id_usuario, ini, hoje.isoformat()))
        total = sum(float(c.get('total') or 0) for c in cats)
        top = sorted(cats, key=lambda c: -float(c.get('total') or 0))[:5]
        linhas = [
            f"• {c.get('dsc_categoria') or 'Sem categoria'}: <b>{_brl(c['total'])}</b>" for c in top]
        texto = (f"📊 <b>Gastos em {hoje.strftime('%B').lower()}: {_brl(total)}</b>\n"
                 + ("\n".join(linhas) if linhas else "Nenhum gasto registrado ainda."))
        return enviar_telegram(chat_id, texto)

    # ---------- util ----------
    @staticmethod
    def _lista(r):
        if r is None:
            return []
        if isinstance(r, list):
            return r
        if isinstance(r, dict):
            # convert_dataframe_to_dict às vezes devolve dict único
            return [r] if r else []
        return list(r)
