import os
import re
import shutil
from datetime import datetime, date

from flask import (Blueprint, render_template, request, redirect, url_for, flash,
                   session, current_app, send_from_directory, abort, jsonify)
from werkzeug.utils import secure_filename

from auth import _validar_usuario
from models import db, Reclamacao, Cliente, MembroEquipe, Evidencia, Historico, Usuario, STATUS, Custo, TIPOS_CUSTO
from servicos import (eh_admin, write_lock, registrar, gerar_codigo, proximo_id_reclamacao, normalizar_pn, normalizar_modo,
                      buscar_recorrencias, aplicar_campos, converter, ABAS, CAMPOS,
                      STATUS_EDITAVEIS)
import backup
from ishikawa_svg import gerar_svg
from analise import SITUACOES, TIPOS_CAUSA, TIPOS_PORQUE, TIPOS_ACAO, STATUS_ACAO, eficacia, LOTES_EFICACIA
from models import CATEGORIAS_6M

bp = Blueprint("rec", __name__)

EXTENSOES = {"pdf", "jpg", "jpeg", "png", "gif", "bmp", "xlsx", "xls", "docx", "doc",
             "csv", "txt", "msg", "eml", "zip", "mp4"}
ABAS_IDS = [a for a, _ in ABAS]


@bp.before_request
def _exigir_login():
    if "usuario" not in session:
        return redirect(url_for("auth.login", next=request.full_path))


def _obter(rid):
    return db.get_or_404(Reclamacao, rid)


def _voltar(rec, aba):
    return redirect(url_for("rec.detalhe", rid=rec.id, aba=aba))


def _so_admin():
    if not eh_admin():
        flash("Só administradores podem fazer isso.", "erro")
        return redirect(url_for("rec.lista"))
    return None


def _bloqueada(rec, aba):
    if rec.status == "FECHADA":
        flash("Reclamação fechada: não pode ser alterada.", "erro")
        return _voltar(rec, aba)
    return None


# ---------------- lista ----------------
def _num_cliente(txt):
    """'099/26' ordena por ano e depois número (26-099 < 26-100); outros formatos, pelos números do texto."""
    txt = (txt or "").strip()
    if (m := re.fullmatch(r"(\d+)\s*/\s*(\d{2,4})", txt)):
        return (0, int(m.group(2)) % 100, int(m.group(1)), txt)
    return (1 if txt else 2, 0, 0, [int(n) if n.isdigit() else n for n in re.split(r"(\d+)", txt.upper())])


ORDENS = {
    "codigo": lambda r: r.codigo or "",
    "cliente": lambda r: (r.cliente.nome, r.codigo or ""),
    "num": lambda r: _num_cliente(r.num_reclamacao_cliente),
    "pn": lambda r: (r.part_number or "", r.codigo or ""),
    "modo": lambda r: (r.modo_falha or "", r.codigo or ""),
    "recebida": lambda r: r.data_recebimento or datetime.min,
    "status": lambda r: (r.status or "", r.codigo or ""),
}


@bp.route("/")
def lista():
    q = Reclamacao.query.join(Cliente)
    cliente_id = request.args.get("cliente", type=int)
    status = request.args.get("status", "")
    pn = request.args.get("pn", "").strip()
    if cliente_id:
        q = q.filter(Reclamacao.cliente_id == cliente_id)
    if status == "ABERTAS":
        q = q.filter(Reclamacao.status != "FECHADA")
    elif status in STATUS:
        q = q.filter(Reclamacao.status == status)
    if pn:
        q = q.filter(Reclamacao.part_number.ilike(f"%{pn}%"))
    ordem = request.args.get("ordem", "recebida")
    if ordem not in ORDENS:
        ordem = "recebida"
    desc = request.args.get("dir", "desc" if ordem == "recebida" else "asc") == "desc"
    recs = sorted(q.all(), key=ORDENS[ordem], reverse=desc)
    return render_template("lista.html", recs=recs, pendencias=_pendencias(), ordem=ordem, desc=desc, clientes=Cliente.query.order_by(Cliente.nome).all(),
                           status_lista=STATUS, filtro={"cliente": cliente_id, "status": status, "pn": pn})


ETAPAS_PRAZO = (("D3", "Contenção (D3)"), ("D4", "Causa raiz (D4)"), ("D8", "Fechamento (D8)"))


def _pendencias():
    """Etapas vencidas ou perto de vencer e ações com prazo até 7 dias, nas reclamações não fechadas."""
    abertas = Reclamacao.query.filter(Reclamacao.status != "FECHADA").all()
    etapas = []
    for r in abertas:
        for etapa, nome in ETAPAS_PRAZO:
            sem = r.semaforo(etapa)
            if sem in ("vermelho", "amarelo"):
                etapas.append({"rec": r, "etapa": etapa, "nome": nome, "prazo": r.prazo(etapa), "sem": sem})
                break   # só a etapa mais urgente de cada reclamação
    etapas.sort(key=lambda e: e["prazo"])
    hoje = date.today()
    primeiro_nome = (session.get("nome") or "").split(" ")[0].lower()
    acoes = []
    for r in abertas:
        for a in r.acoes:
            if a.status != "CONCLUIDA" and a.prazo and (a.prazo - hoje).days <= 7:
                acoes.append({"rec": r, "acao": a, "dias": (a.prazo - hoje).days,
                              "minha": bool(primeiro_nome) and primeiro_nome in (a.responsavel or "").lower()})
        for a in r.contencoes:
            if not a.concluida_em and a.prazo and (a.prazo - hoje).days <= 7:
                acoes.append({"rec": r, "acao": a, "dias": (a.prazo - hoje).days, "aba": "D3",
                              "minha": bool(primeiro_nome) and primeiro_nome in (a.responsavel or "").lower()})
    acoes.sort(key=lambda x: (not x["minha"], x["acao"].prazo))
    # ações todas concluídas, 3+ lotes faturados depois e nenhuma reclamação nova: hora de verificar a eficácia
    prontas = []
    for r in abertas:
        if r.d8_eficaz is not True and r.acoes and all(a.status == "CONCLUIDA" for a in r.acoes):
            ef = eficacia(r)
            if ef and ef.get("pronta"):
                prontas.append({"rec": r, "lotes": len(ef["nfs"]), "base": ef["base"]})
    return {"etapas": etapas, "acoes": acoes, "eficacia": prontas}


# ---------------- abertura ----------------
@bp.route("/nova", methods=["GET", "POST"])
def nova():
    clientes = Cliente.query.order_by(Cliente.nome).all()
    if request.method == "POST":
        f = request.form
        cliente = db.session.get(Cliente, f.get("cliente_id", type=int) or 0)
        pn, modo = normalizar_pn(f.get("part_number")), normalizar_modo(f.get("modo_falha"))
        try:
            qtd = converter("int", f.get("qtd_suspeita"))
            recebida = converter("datetime", f.get("data_recebimento")) or datetime.now()
        except ValueError:
            qtd = recebida = None
        if not cliente or not pn or not modo or recebida is None:
            flash("Preencha cliente, part number e modo de falha (e números/datas válidos).", "erro")
            return render_template("nova.html", clientes=clientes, f=f)

        with write_lock:
            rec = Reclamacao(id=proximo_id_reclamacao(), codigo=gerar_codigo(), cliente_id=cliente.id,
                             num_reclamacao_cliente=f.get("num_reclamacao_cliente", "").strip() or None,
                             part_number=pn, lote=f.get("lote", "").strip() or None,
                             qtd_suspeita=qtd, modo_falha=modo, data_recebimento=recebida)
            db.session.add(rec)
            db.session.flush()
            registrar(rec.id, f"Reclamação aberta ({cliente.nome}, PN {pn}, {modo})")
            db.session.commit()

        recs = buscar_recorrencias(pn, modo, excluir_id=rec.id)
        if recs:
            flash("RECORRÊNCIA: mesmo PN e modo de falha já reclamados em "
                  + ", ".join(r.codigo for r in recs), "alerta")
        flash(f"Reclamação {rec.codigo} aberta.", "ok")
        return _voltar(rec, "DADOS")
    return render_template("nova.html", clientes=clientes, f={})


@bp.route("/api/recorrencias")
def api_recorrencias():
    recs = buscar_recorrencias(request.args.get("pn"), request.args.get("modo"))
    return jsonify([{"codigo": r.codigo, "cliente": r.cliente.nome, "status": r.status,
                     "data": r.data_recebimento.strftime("%d/%m/%Y")} for r in recs])


# ---------------- detalhe ----------------
@bp.route("/<int:rid>")
def detalhe(rid):
    rec = _obter(rid)
    aba = request.args.get("aba", "DADOS")
    if aba not in ABAS_IDS:
        aba = "DADOS"
    evidencias = Evidencia.query.filter_by(reclamacao_id=rec.id, etapa=aba).all()
    historico = (Historico.query.filter_by(reclamacao_id=rec.id)
                 .order_by(Historico.momento.desc(), Historico.id.desc()).all()) if aba == "HIST" else []
    return render_template("detalhe.html", rec=rec, aba=aba, abas=ABAS, campos=CAMPOS.get(aba, []),
                           evidencias=evidencias, historico=historico,
                           recorrencias=buscar_recorrencias(rec.part_number, rec.modo_falha, rec.id),
                           status_editaveis=STATUS_EDITAVEIS,
                           svg=gerar_svg(rec.causas, rec.modo_falha, rec.porques) if aba == "D4" else "",
                           ef=eficacia(rec) if aba == "D8" else None, lotes_eficacia=LOTES_EFICACIA,
                           categorias=CATEGORIAS_6M, situacoes=SITUACOES, tipos_causa=TIPOS_CAUSA, tipos_porque=TIPOS_PORQUE,
                           tipos_acao=TIPOS_ACAO, status_acao=STATUS_ACAO, tipos_custo=TIPOS_CUSTO,
                           hoje=datetime.now().date())


@bp.route("/<int:rid>/salvar/<aba>", methods=["POST"])
def salvar(rid, aba):
    if aba not in CAMPOS:
        abort(404)
    rec = _obter(rid)
    if (r := _bloqueada(rec, aba)):
        return r
    with write_lock:
        try:
            mudancas = aplicar_campos(rec, aba, request.form)
        except ValueError as e:
            db.session.rollback()
            flash(f"Valor inválido em: {e}", "erro")
            return _voltar(rec, aba)
        for m in mudancas:
            registrar(rec.id, m)
        db.session.commit()
    flash(f"{len(mudancas)} alteração(ões) salva(s)." if mudancas else "Nada foi alterado.", "ok")
    return _voltar(rec, aba)


# ---------------- D1 equipe ----------------
@bp.route("/<int:rid>/equipe", methods=["POST"])
def equipe_add(rid):
    rec = _obter(rid)
    if (r := _bloqueada(rec, "D1")):
        return r
    nome = request.form.get("nome", "").strip()
    if not nome:
        flash("Informe o nome do membro.", "erro")
        return _voltar(rec, "D1")
    lider = request.form.get("lider") == "on"
    with write_lock:
        db.session.add(MembroEquipe(reclamacao_id=rec.id, nome=nome,
                                    funcao=request.form.get("funcao", "").strip() or None, lider=lider))
        registrar(rec.id, f"D1 · Membro incluído: {nome}{' (líder)' if lider else ''}")
        db.session.commit()
    return _voltar(rec, "D1")


@bp.route("/<int:rid>/equipe/<int:mid>/remover", methods=["POST"])
def equipe_remover(rid, mid):
    rec = _obter(rid)
    if (r := _bloqueada(rec, "D1")):
        return r
    m = db.get_or_404(MembroEquipe, mid)
    if m.reclamacao_id != rec.id:
        abort(404)
    with write_lock:
        registrar(rec.id, f"D1 · Membro removido: {m.nome}")
        db.session.delete(m)
        db.session.commit()
    return _voltar(rec, "D1")


# ---------------- evidências ----------------
@bp.route("/<int:rid>/evidencia/<aba>", methods=["POST"])
def evidencia_upload(rid, aba):
    if aba not in ABAS_IDS or aba == "HIST":
        abort(404)
    rec = _obter(rid)
    if (r := _bloqueada(rec, aba)):
        return r
    arq = request.files.get("arquivo")
    nome = secure_filename(arq.filename) if arq and arq.filename else ""
    if not nome or nome.rsplit(".", 1)[-1].lower() not in EXTENSOES or "." not in nome:
        flash("Arquivo ausente ou tipo não permitido.", "erro")
        return _voltar(rec, aba)
    salvo = Evidencia.nome_seguro(nome)
    with write_lock:
        arq.save(os.path.join(current_app.config["UPLOAD_FOLDER"], salvo))
        cat = request.form.get("categoria") if aba == "D4" and request.form.get("categoria") in CATEGORIAS_6M else None
        db.session.add(Evidencia(reclamacao_id=rec.id, etapa=aba, arquivo=salvo, categoria=cat,
                                 descricao=request.form.get("descricao", "").strip()[:200] or None))
        registrar(rec.id, f"{aba} · Evidência anexada{' (' + cat + ')' if cat else ''}: {nome}")
        db.session.commit()
    flash("Evidência anexada.", "ok")
    if cat:
        return redirect(url_for("rec.detalhe", rid=rec.id, aba="D4") + f"#m-{CATEGORIAS_6M.index(cat)}")
    return _voltar(rec, aba)


@bp.route("/evidencia/<int:eid>")
def evidencia_baixar(eid):
    ev = db.get_or_404(Evidencia, eid)
    return send_from_directory(current_app.config["UPLOAD_FOLDER"], ev.arquivo,
                               as_attachment=True, download_name=ev.arquivo.split("_", 1)[-1])


@bp.route("/evidencia/<int:eid>/excluir", methods=["POST"])
def evidencia_excluir(eid):
    ev = db.get_or_404(Evidencia, eid)
    rec = _obter(ev.reclamacao_id)
    if (r := _bloqueada(rec, ev.etapa)):
        return r
    caminho = os.path.join(current_app.config["UPLOAD_FOLDER"], ev.arquivo)
    with write_lock:
        registrar(rec.id, f"{ev.etapa} · Evidência excluída: {ev.arquivo.split('_', 1)[-1]}")
        db.session.delete(ev)
        db.session.commit()
        if os.path.isfile(caminho):
            os.remove(caminho)
    flash("Evidência excluída.", "ok")
    return _voltar(rec, ev.etapa)


# ---------------- relatório PDF ----------------
@bp.route("/<int:rid>/pdf")
def relatorio_pdf(rid):
    import relatorio_pdf as rp
    rec = _obter(rid)
    # ?etapa=D4 (pode repetir: ?etapa=D3&etapa=D4); sem etapa = relatório completo
    etapas = [x for x in request.args.getlist("etapa") if x in rp.ETAPAS] or None
    evs = Evidencia.query.filter_by(reclamacao_id=rid).order_by(Evidencia.etapa, Evidencia.categoria, Evidencia.id).all()
    pdf = rp.gerar(rec, evs, current_app.static_folder, session.get("nome") or session.get("usuario"),
                   etapas=etapas, pasta_uploads=current_app.config["UPLOAD_FOLDER"])
    resp = current_app.response_class(pdf, mimetype="application/pdf")
    sufixo = "_" + "_".join(etapas) if etapas else ""
    resp.headers["Content-Disposition"] = f'inline; filename="8D_{rec.codigo}_{rec.part_number}{sufixo}.pdf"'
    return resp


# ---------------- custos ----------------
def _valor_reais(txt):
    """Aceita 1.234,56 / 1234,56 / 1234.56."""
    txt = (txt or "").strip().replace("R$", "").replace(" ", "")
    if "," in txt:
        txt = txt.replace(".", "").replace(",", ".")
    return round(float(txt), 2)


@bp.route("/<int:rid>/custos", methods=["POST"])
def custo_add(rid):
    """Liberado mesmo com a reclamação fechada: o débito do cliente costuma chegar depois."""
    rec = _obter(rid)
    f = request.form
    try:
        valor = _valor_reais(f.get("valor"))
        data = datetime.strptime(f.get("data", ""), "%Y-%m-%d").date() if f.get("data") else date.today()
    except ValueError:
        flash("Valor ou data inválidos.", "erro")
        return _voltar(rec, "CUST")
    if f.get("tipo") not in TIPOS_CUSTO or valor <= 0:
        flash("Escolha o tipo e informe um valor maior que zero.", "erro")
        return _voltar(rec, "CUST")
    desc = f.get("descricao", "").strip()[:200] or None
    with write_lock:
        db.session.add(Custo(reclamacao_id=rec.id, tipo=f["tipo"], descricao=desc, valor=valor, data=data))
        registrar(rec.id, f"Custo incluído [{f['tipo']}]: R$ {valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
                  + (f" - {desc}" if desc else ""))
        db.session.commit()
    return _voltar(rec, "CUST")


@bp.route("/<int:rid>/custos/<int:cid>/excluir", methods=["POST"])
def custo_excluir(rid, cid):
    rec = _obter(rid)
    c = db.get_or_404(Custo, cid)
    if c.reclamacao_id != rec.id:
        abort(404)
    with write_lock:
        registrar(rec.id, f"Custo excluído [{c.tipo}]: R$ {c.valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", "."))
        db.session.delete(c)
        db.session.commit()
    return _voltar(rec, "CUST")


@bp.route("/<int:rid>/excluir", methods=["POST"])
def reclamacao_excluir(rid):
    """Apaga a reclamação inteira (equipe, causas, ações, evidências e análises da IA).
    O histórico fica guardado (é imutável), com o registro da exclusão.
    Exige digitar o código da reclamação para confirmar."""
    if (r := _so_admin()):
        return r
    rec = _obter(rid)
    if request.form.get("confirmacao", "").strip().upper() != rec.codigo.upper():
        flash(f"Para excluir, digite o código {rec.codigo} exatamente.", "erro")
        return _voltar(rec, "D1")
    pasta_up = current_app.config["UPLOAD_FOLDER"]
    arquivos = [os.path.join(pasta_up, e.arquivo) for e in Evidencia.query.filter_by(reclamacao_id=rid)]
    banco = os.path.splitext(os.path.basename(current_app.config["SQLALCHEMY_DATABASE_URI"]))[0]
    analises = os.path.join(current_app.instance_path,
                            "analises" if banco == "reclamacao" else f"analises_{banco}", str(rid))
    codigo = rec.codigo
    with write_lock:
        Evidencia.query.filter_by(reclamacao_id=rid).delete()
        # o histórico é imutável: fica no banco, com o registro de quem excluiu
        registrar(rid, f"Reclamação {codigo} excluída ({rec.cliente.nome}, PN {rec.part_number}, {rec.modo_falha})")
        db.session.delete(rec)   # equipe, causas, porquês e ações saem em cascata
        db.session.commit()
        for a in arquivos:
            if os.path.isfile(a):
                os.remove(a)
        shutil.rmtree(analises, ignore_errors=True)
    current_app.logger.warning("Reclamação %s excluída por %s", codigo, session.get("usuario"))
    flash(f"Reclamação {codigo} excluída.", "ok")
    return redirect(url_for("rec.lista"))


@bp.route("/usuarios/<int:uid>/excluir", methods=["POST"])
def usuario_excluir(uid):
    if (r := _so_admin()):
        return r
    u = db.get_or_404(Usuario, uid)
    if u.login == session["usuario"]:
        flash("Você não pode excluir o próprio usuário.", "erro")
    else:
        with write_lock:
            db.session.delete(u)   # o histórico guarda o login como texto, nada se perde
            db.session.commit()
        flash(f"Usuário '{u.login}' excluído.", "ok")
    return redirect(url_for("rec.usuarios"))


@bp.route("/usuarios/<int:uid>/admin", methods=["POST"])
def usuario_admin(uid):
    if (r := _so_admin()):
        return r
    u = db.get_or_404(Usuario, uid)
    if u.login == session["usuario"]:
        flash("Você não pode tirar o próprio perfil de administrador.", "erro")
    else:
        with write_lock:
            u.admin = not u.admin
            db.session.commit()
        flash(f"'{u.login}' agora é {'administrador' if u.admin else 'analista'}.", "ok")
    return redirect(url_for("rec.usuarios"))


# ---------------- backup ----------------
@bp.route("/backup", methods=["GET", "POST"])
def backups():
    if (r := _so_admin()):
        return r
    if request.method == "POST":
        banco = current_app.config["SQLALCHEMY_DATABASE_URI"].removeprefix("sqlite:///")
        try:
            caminho = backup.fazer(current_app.instance_path, banco)
            flash(f"Backup criado: {caminho}", "ok")
        except Exception as e:
            flash(f"Falha no backup: {e}", "erro")
        return redirect(url_for("rec.backups"))
    return render_template("backup.html", pasta=backup.pasta_destino(current_app.instance_path),
                           itens=backup.listar(current_app.instance_path), dias=backup.DIAS_GUARDAR)


@bp.errorhandler(413)
def _grande_demais(_):
    flash("Arquivo maior que 20 MB.", "erro")
    return redirect(request.referrer or url_for("rec.lista"))


# ---------------- usuários ----------------
@bp.route("/usuarios", methods=["GET", "POST"])
def usuarios():
    if (r := _so_admin()):
        return r
    if request.method == "POST":
        f = request.form
        login_, nome = f.get("login", "").strip(), f.get("nome", "").strip()
        erro = _validar_usuario(login_, nome, f.get("senha", ""), f.get("confirmacao", ""))
        if not erro and Usuario.query.filter_by(login=login_).first():
            erro = f"O login '{login_}' já existe."
        if erro:
            flash(erro, "erro")
        else:
            with write_lock:
                u = Usuario(login=login_, nome=nome)
                u.definir_senha(f["senha"])
                db.session.add(u)
                db.session.commit()
            flash(f"Usuário '{login_}' criado.", "ok")
        return redirect(url_for("rec.usuarios"))
    return render_template("usuarios.html", usuarios=Usuario.query.order_by(Usuario.nome).all())


@bp.route("/usuarios/<int:uid>/ativo", methods=["POST"])
def usuario_ativo(uid):
    if (r := _so_admin()):
        return r
    u = db.get_or_404(Usuario, uid)
    if u.login == session["usuario"]:
        flash("Você não pode desativar o próprio usuário.", "erro")
    else:
        with write_lock:
            u.ativo = not u.ativo
            db.session.commit()
        flash(f"Usuário '{u.login}' {'ativado' if u.ativo else 'desativado'}.", "ok")
    return redirect(url_for("rec.usuarios"))


@bp.route("/usuarios/<int:uid>/senha", methods=["POST"])
def usuario_senha(uid):
    if (r := _so_admin()):
        return r
    u = db.get_or_404(Usuario, uid)
    erro = _validar_usuario(u.login, u.nome, request.form.get("senha", ""), request.form.get("confirmacao", ""))
    if erro:
        flash(erro, "erro")
    else:
        with write_lock:
            u.definir_senha(request.form["senha"])
            db.session.commit()
        flash(f"Senha de '{u.login}' redefinida.", "ok")
    return redirect(url_for("rec.usuarios"))
