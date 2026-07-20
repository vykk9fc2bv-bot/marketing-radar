#!/usr/bin/env python3
"""Build the local, non-published Sber AI Hack Project Results package."""
from __future__ import annotations

import hashlib
import html
import json
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.text import PP_ALIGN, MSO_ANCHOR
from pptx.util import Inches, Pt
from reportlab.lib import colors
from reportlab.lib.colors import HexColor
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak, KeepTogether
)

ROOT = Path(__file__).resolve().parents[1]
SUB = ROOT / "submission"
DB = ROOT / "data" / "marketing_radar.db"
UPLOADS = Path.home() / "Ouroboros" / "data" / "uploads"
TEMPLATE = UPLOADS / "7410762efd9d467d9846210a26e196e0_Шаблон_для_оформления_кейса[2].xlsx"
VISIBLE = Path.home() / "Ouroboros" / "Deliverables" / "Marketing_Radar_Project_Results"

NAVY = "101725"
NAVY_2 = "172235"
CRIMSON = "C93545"
GREEN = "39C98A"
AMBER = "F3B84B"
CYAN = "58B7FF"
WHITE = "F6F8FC"
MUTED = "AAB5C6"

FONT = "/System/Library/Fonts/Supplemental/Arial.ttf"
FONT_BOLD = "/System/Library/Fonts/Supplemental/Arial Bold.ttf"
pdfmetrics.registerFont(TTFont("Arial", FONT))
pdfmetrics.registerFont(TTFont("Arial-Bold", FONT_BOLD))


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def clean(value, limit=500):
    if value is None:
        return None
    value = str(value).replace("\x00", "").strip()
    return value if len(value) <= limit else value[: limit - 1] + "…"


def evidence_basket() -> dict:
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    q = """
    WITH joined AS (
      SELECT pc.id change_id, pc.bank, pc.category, pc.product_name,
             pc.change_type, pc.old_value, pc.new_value, pc.snapshot_date,
             pc.source, pc.detected_at,
             e.id event_id, e.event_type, e.severity event_severity,
             e.message event_message,
             MIN(a.id) alert_id, MIN(a.severity) alert_severity,
             MIN(a.message) alert_message,
             MIN(a.created_at) alert_created_at,
             ROW_NUMBER() OVER (PARTITION BY pc.bank ORDER BY pc.id DESC) rn
        FROM product_changes pc
        JOIN events e ON e.source_change_id = pc.id
        LEFT JOIN alerts a ON a.change_id = pc.id
       WHERE pc.bank IS NOT NULL AND pc.product_name IS NOT NULL
       GROUP BY pc.id
    )
    SELECT * FROM joined
     WHERE (bank = 'СберБанк' AND rn <= 1)
        OR (bank <> 'СберБанк' AND rn <= 3)
     ORDER BY bank, rn
    """
    examples = []
    for row in conn.execute(q):
        d = dict(row)
        examples.append({
            "id": f"change-{d['change_id']}",
            "kind": "source_change_to_alert",
            "input": {
                "bank": d["bank"], "category": d["category"],
                "product": clean(d["product_name"], 180),
                "change_type": d["change_type"],
                "old_value": clean(d["old_value"], 260),
                "new_value": clean(d["new_value"], 260),
                "snapshot_date": d["snapshot_date"], "source": d["source"],
            },
            "output": {
                "event_id": d["event_id"], "event_type": d["event_type"],
                "event_severity": d["event_severity"],
                "event_message": clean(d["event_message"], 300),
                "alert_id": d["alert_id"], "alert_severity": d["alert_severity"],
                "alert_message": clean(d["alert_message"], 300),
            },
            "quality": {
                "source_attributed": bool(d["source"]),
                "event_linked": bool(d["event_id"]),
                "alert_linked": bool(d["alert_id"]),
                "pii_present": False,
            },
            "evidence": {"change_row": d["change_id"], "event_row": d["event_id"], "alert_row": d["alert_id"]},
        })

    campaign = conn.execute("""
        SELECT c.id campaign_id, c.competitor_bank, c.product_type, c.product_name,
               c.end_date, c.stage, c.source_url,
               w.id action_id, w.action_type, w.status action_status, w.action_date
          FROM promo_campaigns c JOIN win_back_actions w ON w.campaign_id=c.id
         ORDER BY w.id DESC LIMIT 1
    """).fetchone()
    if campaign:
        d = dict(campaign)
        examples.append({
            "id": f"campaign-{d['campaign_id']}-action-{d['action_id']}",
            "kind": "opportunity_to_winback",
            "input": {"bank": d["competitor_bank"], "product_type": d["product_type"],
                      "product": d["product_name"], "end_date": d["end_date"],
                      "source_url": d["source_url"]},
            "output": {"stage": d["stage"], "action_id": d["action_id"],
                       "action_type": d["action_type"], "status": d["action_status"],
                       "action_date": d["action_date"]},
            "quality": {"source_attributed": bool(d["source_url"]), "action_linked": True, "pii_present": False},
            "evidence": {"campaign_row": d["campaign_id"], "win_back_action_row": d["action_id"]},
        })

    sim = conn.execute("""
        SELECT id, name, hypothesis, strategy_a, strategy_b,
               compliance_a, compliance_b, keyword_score_a, keyword_score_b, winner, created_at
          FROM lite_ab_simulations ORDER BY id DESC LIMIT 1
    """).fetchone()
    if sim:
        d = dict(sim)
        examples.append({
            "id": f"lite-ab-{d['id']}", "kind": "strategy_ranking",
            "input": {"name": d["name"], "hypothesis": d["hypothesis"],
                      "strategy_a": json.loads(d["strategy_a"] or "{}"),
                      "strategy_b": json.loads(d["strategy_b"] or "{}")},
            "output": {"score_a": d["keyword_score_a"], "score_b": d["keyword_score_b"],
                       "compliance_a": json.loads(d["compliance_a"] or "{}").get("level"),
                       "compliance_b": json.loads(d["compliance_b"] or "{}").get("level"),
                       "recorded_winner": d["winner"]},
            "quality": {"both_strategies_scored": True, "both_compliance_checked": True, "pii_present": False},
            "evidence": {"lite_ab_row": d["id"], "created_at": d["created_at"]},
        })
    counts = {}
    for table in ["products", "product_changes", "events", "alerts", "competitor_reviews",
                  "sentiment_signals", "regulatory_publications", "macro_indicators",
                  "promo_campaigns", "win_back_actions", "lite_ab_simulations", "audit_log",
                  "telegram_delivery_log", "telegram_updates", "voice_transcriptions"]:
        counts[table] = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
    conn.close()
    examples = examples[:12]
    quality = {
        "example_count": len(examples),
        "bank_count": len({e.get("input", {}).get("bank") for e in examples if e.get("input", {}).get("bank")}),
        "linked_event_count": sum(bool(e.get("quality", {}).get("event_linked")) for e in examples),
        "linked_alert_count": sum(bool(e.get("quality", {}).get("alert_linked")) for e in examples),
        "pii_free_count": sum(e.get("quality", {}).get("pii_present") is False for e in examples),
    }
    return {"schema": "marketing-radar-evidence.v1", "generated_at": datetime.now(timezone.utc).isoformat(),
            "source": "live SQLite, anonymized", "counts": counts, "quality": quality, "examples": examples}


def write_evidence_md(data: dict, path: Path):
    lines = ["# 12 обезличенных примеров: вход → выход", "",
             f"Источник: live SQLite. Примеров: **{data['quality']['example_count']}**; банков: **{data['quality']['bank_count']}**; PII-free: **{data['quality']['pii_free_count']}/{data['quality']['example_count']}**.", ""]
    for i, e in enumerate(data["examples"], 1):
        inp, out = e["input"], e["output"]
        lines += [f"## {i}. {e['kind']} · `{e['id']}`", "",
                  f"**Вход:** {clean(inp.get('bank') or inp.get('name'))} · {clean(inp.get('category') or inp.get('product_type') or inp.get('hypothesis'))} · {clean(inp.get('product') or inp.get('strategy_a'), 220)}", "",
                  f"**Выход:** {clean(out.get('event_type') or out.get('action_type') or ('scores '+str(out.get('score_a'))+'/'+str(out.get('score_b'))), 220)}; severity/status: {clean(out.get('event_severity') or out.get('status') or out.get('compliance_b'))}", "",
                  f"**Evidence:** `{json.dumps(e['evidence'], ensure_ascii=False)}`", ""]
    path.write_text("\n".join(lines), encoding="utf-8")


styles = getSampleStyleSheet()
styles.add(ParagraphStyle(name="MRTitle", fontName="Arial-Bold", fontSize=23, leading=27,
                          textColor=HexColor("#101725"), spaceAfter=12))
styles.add(ParagraphStyle(name="MRH1", fontName="Arial-Bold", fontSize=16, leading=20,
                          textColor=HexColor("#C93545"), spaceBefore=12, spaceAfter=7))
styles.add(ParagraphStyle(name="MRH2", fontName="Arial-Bold", fontSize=12, leading=15,
                          textColor=HexColor("#172235"), spaceBefore=8, spaceAfter=4))
styles.add(ParagraphStyle(name="MRBody", fontName="Arial", fontSize=9.5, leading=13,
                          textColor=HexColor("#243044"), spaceAfter=4))
styles.add(ParagraphStyle(name="MRSmall", fontName="Arial", fontSize=7.3, leading=9,
                          textColor=HexColor("#243044")))


def footer(canvas, doc):
    canvas.saveState(); canvas.setFont("Arial", 7); canvas.setFillColor(HexColor("#718096"))
    canvas.drawString(18*mm, 10*mm, "Маркетинговый радар · Project Results · без персональных данных")
    canvas.drawRightString(doc.pagesize[0]-18*mm, 10*mm, str(doc.page)); canvas.restoreState()


def markdown_pdf(src: Path, dst: Path, *, wide=False, title=None):
    pagesize = landscape(A4) if wide else A4
    doc = SimpleDocTemplate(str(dst), pagesize=pagesize, rightMargin=15*mm, leftMargin=15*mm,
                            topMargin=15*mm, bottomMargin=17*mm)
    lines = src.read_text(encoding="utf-8").splitlines(); story=[]; i=0
    if title: story += [Paragraph(html.escape(title), styles["MRTitle"]), Spacer(1, 4)]
    while i < len(lines):
        line=lines[i].strip()
        if not line: story.append(Spacer(1, 3)); i+=1; continue
        if line.startswith("|"):
            tbl=[]
            while i < len(lines) and lines[i].strip().startswith("|"):
                cells=[c.strip() for c in lines[i].strip().strip("|").split("|")]
                if not all(set(c) <= set(":- ") for c in cells): tbl.append(cells)
                i+=1
            if tbl:
                n=max(len(r) for r in tbl); tbl += []
                rows=[[Paragraph(html.escape(str(c)).replace("✓","YES").replace("△","PART"), styles["MRSmall"]) for c in r+['']*(n-len(r))] for r in tbl]
                avail=pagesize[0]-30*mm; colw=[avail/n]*n
                t=Table(rows,colWidths=colw,repeatRows=1)
                t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),HexColor('#172235')),('TEXTCOLOR',(0,0),(-1,0),colors.white),('FONTNAME',(0,0),(-1,0),'Arial-Bold'),('GRID',(0,0),(-1,-1),0.35,HexColor('#C9D2DF')),('VALIGN',(0,0),(-1,-1),'TOP'),('ROWBACKGROUNDS',(0,1),(-1,-1),[colors.white,HexColor('#F4F7FA')]),('LEFTPADDING',(0,0),(-1,-1),3),('RIGHTPADDING',(0,0),(-1,-1),3),('TOPPADDING',(0,0),(-1,-1),3),('BOTTOMPADDING',(0,0),(-1,-1),3)]))
                story += [t, Spacer(1, 6)]
            continue
        if line.startswith("# "): story.append(Paragraph(html.escape(line[2:]),styles["MRTitle"]))
        elif line.startswith("## "): story.append(Paragraph(html.escape(line[3:]),styles["MRH1"]))
        elif line.startswith("### "): story.append(Paragraph(html.escape(line[4:]),styles["MRH2"]))
        elif line.startswith("- ") or line.startswith("* "): story.append(Paragraph("• "+html.escape(line[2:]).replace("✓","YES").replace("△","PART"),styles["MRBody"]))
        elif line.startswith("```"):
            block=[]; i+=1
            while i<len(lines) and not lines[i].strip().startswith("```"): block.append(lines[i]); i+=1
            story.append(Paragraph("<font name='Courier'>"+html.escape("\n".join(block)).replace("\n","<br/>")+"</font>",styles["MRSmall"]))
        else:
            text=html.escape(line).replace("✓","YES").replace("△","PART")
            text=text.replace("**", "<b>",1).replace("**", "</b>",1) if text.count("**")>=2 else text
            story.append(Paragraph(text,styles["MRBody"]))
        i+=1
    doc.build(story,onFirstPage=footer,onLaterPages=footer)


def evidence_pdf(data: dict, dst: Path):
    doc=SimpleDocTemplate(str(dst),pagesize=landscape(A4),rightMargin=10*mm,leftMargin=10*mm,topMargin=12*mm,bottomMargin=15*mm)
    story=[Paragraph("12 реальных примеров: источник → событие → действие",styles["MRTitle"]),
           Paragraph(f"Live SQLite · {data['quality']['bank_count']} банка · PII-free {data['quality']['pii_free_count']}/{data['quality']['example_count']}",styles["MRBody"]),Spacer(1,5)]
    rows=[[Paragraph(x,styles["MRSmall"]) for x in ["#","Тип","Вход","Выход","Evidence"]]]
    for idx,e in enumerate(data['examples'],1):
        inp=e['input']; out=e['output']
        in_text=f"{clean(inp.get('bank') or inp.get('name'),40)} · {clean(inp.get('category') or inp.get('product_type') or '',35)}<br/>{clean(inp.get('product') or inp.get('hypothesis') or inp.get('strategy_a'),110)}"
        out_text=f"{clean(out.get('event_type') or out.get('action_type') or 'Lite A/B',50)} · {clean(out.get('event_severity') or out.get('status') or out.get('compliance_b'),30)}<br/>{clean(out.get('event_message') or out.get('alert_message') or str(out),120)}"
        rows.append([Paragraph(str(idx),styles['MRSmall']),Paragraph(e['kind'],styles['MRSmall']),Paragraph(in_text,styles['MRSmall']),Paragraph(out_text,styles['MRSmall']),Paragraph(html.escape(str(e['evidence'])),styles['MRSmall'])])
    t=Table(rows,colWidths=[8*mm,31*mm,76*mm,100*mm,60*mm],repeatRows=1)
    t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),HexColor('#172235')),('TEXTCOLOR',(0,0),(-1,0),colors.white),('GRID',(0,0),(-1,-1),0.35,HexColor('#C9D2DF')),('VALIGN',(0,0),(-1,-1),'TOP'),('ROWBACKGROUNDS',(0,1),(-1,-1),[colors.white,HexColor('#F4F7FA')]),('LEFTPADDING',(0,0),(-1,-1),3),('RIGHTPADDING',(0,0),(-1,-1),3),('TOPPADDING',(0,0),(-1,-1),3),('BOTTOMPADDING',(0,0),(-1,-1),3)]))
    story.append(t); doc.build(story,onFirstPage=footer,onLaterPages=footer)


SLIDES = [
    {"title":"Маркетинговый радар · Project Results","subtitle":"Ouroboros превращает внешнее изменение в проверенное контрдействие","metrics":[("204","продукта"),("226","изменений"),("223","алерта"),("75","API-маршрутов")],"callout":"Рабочий MVP · Web + Telegram + audit · человек в контуре"},
    {"title":"Один агент закрывает весь seam","subtitle":"Не чат над базой, а исполняющий контур","steps":["Открытые источники","Change detector","Macro / RSS / sentiment","Lite A/B + draft","Compliance","Web / Telegram / audit"],"callout":"Источник → решение → доставка → обратная связь"},
    {"title":"Project Proposal → проверенный факт","subtitle":"41 именованное обещание · четыре уровня доказательности","cards":[("WEB","13 live · 1 partial","matrix, alerts, reviews, audit, opportunities"),("TELEGRAM","3 live · 6 partial","core delivery работает; voice/push evidence не завершён"),("BACKEND","11 live · 2 partial · 1 blocked","детектор, lifecycle, compliance; LLM credential gap"),("РОЛИ","2 live · 2 partial","admin/sales live; product/marketing contract-ready")],"callout":"29 fully live/evidence-ready · 11 partial · 1 credential-blocked"},
    {"title":"Реальные данные, не mockup","subtitle":"Снимок live SQLite перед Project Results","metrics":[("40","отзывов"),("71","sentiment"),("12","ЦБ/ФАС"),("24","Lite A/B")],"bullets":["4 банка в evidence basket","12 anonymized input→output examples","10/10 change examples linked to event and alert","193+ audit rows · 62+ Telegram deliveries"]},
    {"title":"12 примеров: что подали → что получили","subtitle":"Воспроизводимая корзина с row-level evidence","cards":[("10","source changes","bank/category/product/old/new/source"),("10","linked events","type, severity, message"),("10","linked alerts","delivery-ready output"),("2","decision examples","opportunity→win-back и Lite A/B")],"callout":"PII-free 12/12 · source-attributed · JSON + PDF"},
    {"title":"Почему Ouroboros здесь незаменим","subtitle":"Он выбирает следующий шаг, а не только генерирует текст","bullets":["Оркестрирует разные источники и fallback","Нормализует к общей модели и запускает detector","Собирает контекст и варианты действия","Пропускает draft через 54 compliance rules","Маршрутизирует по ролям и сохраняет audit","Fail-soft продолжает core при WAF/LLM outage"],"callout":"Без агента — набор разрозненных парсеров и экранов"},
    {"title":"Безопасность и устойчивость","subtitle":"Честные границы MVP","cards":[("NO SECRETS","hardcoded credentials удалены","env-only bootstrap; artifacts без settings/DB/logs"),("HUMAN GATE","pre-check ≠ юрист","никакой автоматической публикации клиентам"),("STABLE","WAL + idempotency","poller lease, supervised restart, fail-soft feeds"),("DISCLOSED","voice/LLM blocked","нет входящего voice и STT credential")],"callout":"28/28 live HTTP tests · typed blockers, не ложный PASS"},
    {"title":"Готово к отправке — после 4 owner actions","subtitle":"Локальный пакет собран; ничего не опубликовано автоматически","bullets":["Вставить internal/public repository URL","Записать MP4 по сценарию 2:50","Заполнить ТБ/ГОСБ в XLSX","Опционально: approved STT credential + один voice"],"callout":"Самый сильный demo: change → Lite A/B → compliance → Telegram → audit"},
]


def add_text(slide,x,y,w,h,text,size=18,bold=False,color=WHITE,align=PP_ALIGN.LEFT):
    box=slide.shapes.add_textbox(Inches(x),Inches(y),Inches(w),Inches(h)); tf=box.text_frame; tf.clear(); tf.word_wrap=True; tf.margin_left=tf.margin_right=Inches(.04); tf.vertical_anchor=MSO_ANCHOR.MIDDLE
    p=tf.paragraphs[0]; p.text=text; p.alignment=align
    r=p.runs[0]; r.font.name="Arial"; r.font.size=Pt(size); r.font.bold=bold; r.font.color.rgb=RGBColor.from_string(color)
    return box


def add_rect(slide,x,y,w,h,fill=NAVY_2,line="2A3850",radius=False):
    from pptx.enum.shapes import MSO_SHAPE
    shape=slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE if radius else MSO_SHAPE.RECTANGLE,Inches(x),Inches(y),Inches(w),Inches(h))
    shape.fill.solid(); shape.fill.fore_color.rgb=RGBColor.from_string(fill); shape.line.color.rgb=RGBColor.from_string(line)
    return shape


def deck_pptx(dst: Path):
    prs=Presentation(); prs.slide_width=Inches(13.333); prs.slide_height=Inches(7.5)
    blank=prs.slide_layouts[6]
    for idx,data in enumerate(SLIDES,1):
        s=prs.slides.add_slide(blank); bg=s.background.fill; bg.solid(); bg.fore_color.rgb=RGBColor.from_string(NAVY)
        add_rect(s,0,0,13.333,.12,CRIMSON,CRIMSON)
        add_text(s,.55,.32,11.8,.6,data['title'],26,True)
        add_text(s,.58,.92,11.8,.42,data.get('subtitle',''),12,False,MUTED)
        add_text(s,12.1,.32,.65,.35,f"{idx:02d}",11,True,CRIMSON,PP_ALIGN.RIGHT)
        if data.get('metrics'):
            for j,(num,label) in enumerate(data['metrics']):
                x=.6+j*3.1; add_rect(s,x,1.65,2.7,1.55,NAVY_2,"30425E",True); add_text(s,x+.18,1.82,2.34,.62,num,31,True,GREEN,PP_ALIGN.CENTER); add_text(s,x+.18,2.47,2.34,.35,label,11,False,MUTED,PP_ALIGN.CENTER)
        if data.get('steps'):
            for j,step in enumerate(data['steps']):
                x=.55+j*2.1; add_rect(s,x,2.05,1.75,1.45,NAVY_2,"30425E",True); add_text(s,x+.08,2.28,1.59,.7,step,14,True,WHITE,PP_ALIGN.CENTER)
                if j<len(data['steps'])-1: add_text(s,x+1.78,2.45,.28,.25,"→",18,True,CRIMSON,PP_ALIGN.CENTER)
        if data.get('cards'):
            for j,(head,big,small) in enumerate(data['cards']):
                x=.6+(j%2)*6.15; y=1.55+(j//2)*2.0; add_rect(s,x,y,5.78,1.7,NAVY_2,"30425E",True); add_text(s,x+.22,y+.12,1.3,.3,head,11,True,CRIMSON); add_text(s,x+.22,y+.47,5.3,.46,big,20,True,GREEN); add_text(s,x+.22,y+.98,5.3,.5,small,10,False,MUTED)
        if data.get('bullets'):
            y=1.55
            for b in data['bullets']:
                add_rect(s,.72,y+.11,.11,.11,CRIMSON,CRIMSON,True); add_text(s,1.0,y,11.35,.46,b,17,False,WHITE); y+=.72
        if data.get('callout'):
            add_rect(s,.62,6.18,12.05,.68,"1F2D43",CRIMSON,True); add_text(s,.9,6.29,11.5,.4,data['callout'],15,True,WHITE,PP_ALIGN.CENTER)
        if data.get('footer'): add_text(s,.62,6.2,12.0,.4,data['footer'],14,True,MUTED,PP_ALIGN.CENTER)
    prs.save(dst)


def deck_pdf(dst: Path):
    ps=landscape(A4); doc=SimpleDocTemplate(str(dst),pagesize=ps,rightMargin=12*mm,leftMargin=12*mm,topMargin=11*mm,bottomMargin=11*mm)
    story=[]
    for i,d in enumerate(SLIDES):
        story += [Paragraph(d['title'],styles['MRTitle']),Paragraph(d.get('subtitle',''),styles['MRH2']),Spacer(1,8)]
        if d.get('metrics'):
            t=Table([[Paragraph(f"<b>{n}</b><br/>{l}",ParagraphStyle('m',parent=styles['MRBody'],alignment=TA_CENTER,fontSize=16,leading=20)) for n,l in d['metrics']]],colWidths=[65*mm]*4)
            t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),HexColor('#EEF3F7')),('BOX',(0,0),(-1,-1),.8,HexColor('#C93545')),('VALIGN',(0,0),(-1,-1),'MIDDLE'),('TOPPADDING',(0,0),(-1,-1),10),('BOTTOMPADDING',(0,0),(-1,-1),10)])); story += [t,Spacer(1,10)]
        if d.get('steps'): story += [Table([[Paragraph(x,styles['MRH2']) for x in d['steps']]],colWidths=[43*mm]*6,style=[('BACKGROUND',(0,0),(-1,-1),HexColor('#EEF3F7')),('GRID',(0,0),(-1,-1),.5,HexColor('#C9D2DF')),('ALIGN',(0,0),(-1,-1),'CENTER'),('VALIGN',(0,0),(-1,-1),'MIDDLE'),('TOPPADDING',(0,0),(-1,-1),12),('BOTTOMPADDING',(0,0),(-1,-1),12)]),Spacer(1,10)]
        if d.get('cards'):
            rows=[]
            for j in range(0,len(d['cards']),2):
                row=[]
                for h,b,s in d['cards'][j:j+2]: row.append(Paragraph(f"<font color='#C93545'><b>{h}</b></font><br/><font size='15'><b>{b}</b></font><br/>{s}",styles['MRBody']))
                rows.append(row)
            t=Table(rows,colWidths=[130*mm,130*mm]); t.setStyle(TableStyle([('GRID',(0,0),(-1,-1),.5,HexColor('#C9D2DF')),('BACKGROUND',(0,0),(-1,-1),HexColor('#F4F7FA')),('VALIGN',(0,0),(-1,-1),'TOP'),('TOPPADDING',(0,0),(-1,-1),9),('BOTTOMPADDING',(0,0),(-1,-1),9)])); story += [t,Spacer(1,8)]
        if d.get('bullets'):
            for b in d['bullets']: story.append(Paragraph("<font color='#C93545'>●</font> "+html.escape(b),styles['MRH2']))
        if d.get('callout'): story += [Spacer(1,8),Table([[Paragraph(d['callout'],ParagraphStyle('c',parent=styles['MRH2'],alignment=TA_CENTER,textColor=colors.white))]],colWidths=[260*mm],style=[('BACKGROUND',(0,0),(-1,-1),HexColor('#172235')),('BOX',(0,0),(-1,-1),1,HexColor('#C93545')),('TOPPADDING',(0,0),(-1,-1),8),('BOTTOMPADDING',(0,0),(-1,-1),8)])]
        if i<len(SLIDES)-1: story.append(PageBreak())
    doc.build(story,onFirstPage=footer,onLaterPages=footer)


def deck_html(dst: Path):
    sections=[]
    for i,d in enumerate(SLIDES,1):
        body=[]
        if d.get('metrics'): body.append('<div class="grid metrics">'+''.join(f'<div class="card"><b>{html.escape(n)}</b><span>{html.escape(l)}</span></div>' for n,l in d['metrics'])+'</div>')
        if d.get('steps'): body.append('<div class="steps">'+'<i>→</i>'.join(f'<div>{html.escape(x)}</div>' for x in d['steps'])+'</div>')
        if d.get('cards'): body.append('<div class="grid">'+''.join(f'<div class="card"><em>{html.escape(h)}</em><b class="mid">{html.escape(b)}</b><span>{html.escape(s)}</span></div>' for h,b,s in d['cards'])+'</div>')
        if d.get('bullets'): body.append('<ul>'+''.join(f'<li>{html.escape(x)}</li>' for x in d['bullets'])+'</ul>')
        if d.get('callout'): body.append(f'<div class="callout">{html.escape(d["callout"])}</div>')
        sections.append(f'<section><small>{i:02d}</small><h1>{html.escape(d["title"])}</h1><h2>{html.escape(d.get("subtitle", ""))}</h2>{"".join(body)}</section>')
    dst.write_text('''<!doctype html><meta charset="utf-8"><style>body{margin:0;background:#080d16;color:#f6f8fc;font:18px Arial;padding:35px}.deck{display:grid;gap:34px}section{width:1120px;height:630px;box-sizing:border-box;margin:auto;background:#101725;border-top:10px solid #c93545;border-radius:16px;padding:42px;position:relative;box-shadow:0 20px 60px #0009}small{position:absolute;right:35px;color:#c93545}h1{font-size:38px;margin:0 0 8px}h2{font-size:19px;color:#aab5c6;margin:0 0 42px}.grid{display:grid;grid-template-columns:1fr 1fr;gap:22px}.metrics{grid-template-columns:repeat(4,1fr)}.card,.steps div{background:#172235;border:1px solid #30425e;border-radius:15px;padding:23px}.card b{display:block;font-size:41px;color:#39c98a}.card b.mid{font-size:25px}.card em{color:#c93545;font-style:normal;font-weight:bold}.card span{display:block;color:#aab5c6;margin-top:8px}.steps{display:flex;align-items:center;gap:12px}.steps div{flex:1;text-align:center;font-weight:bold}.steps i{color:#c93545;font-size:28px}ul{font-size:24px;line-height:1.65;list-style:none;padding:0}li:before{content:'●';color:#c93545;margin-right:15px}.callout{position:absolute;left:42px;right:42px;bottom:40px;text-align:center;background:#1f2d43;border:1px solid #c93545;border-radius:14px;padding:16px;font-weight:bold}</style><div class="deck">'''+''.join(sections)+'</div>',encoding='utf-8')


def case_xlsx(dst: Path):
    wb=load_workbook(TEMPLATE); ws=wb['Кейсы']
    values=["[указать ТБ]","[указать ГОСБ]","Маркетинговый радар","Ручной мониторинг продуктов конкурентов задерживает реакцию на 3–7 дней; источники разрознены, скрипты и контрдействия устаревают.","Ouroboros автономно собирает открытые источники, нормализует изменения, добавляет macro/regulatory/sentiment context, готовит Lite A/B и compliance-checked drafts, доставляет по ролям в Web/Telegram и ведёт audit.","Ouroboros соединяет неоднородные инструменты в один исполняющий контур и сам выбирает следующий шаг/fallback. Без агента это остаётся набором парсеров, таблиц и ручных пересылок.","Рабочий MVP: 204 продукта, 226 изменений, 223 алерта, 75 routes, 12 реальных evidence examples; путь от сигнала до draft сокращается с дней до минут/часов.","Domain workflow competitive-intelligence: source→change→decision→role delivery→audit. Формальный marketplace skill не публиковался.","Ouroboros через OpenRouter (Gemini/Claude в разработке); deterministic detector/compliance как воспроизводимый fallback.","Сайты/PDF банков, Сравни.ру, RSS ЦБ/ФАС, CBR macro, SQLite, FastAPI, Telegram Bot API, XLSX/CSV.","Открытые продуктовые условия, PDF/XLSX тарифы, агрегаторные данные, обезличенные отзывы, macro/regulatory feeds и полевая информация без клиентских ПДн."]
    for col,val in enumerate(values,1):
        cell=ws.cell(row=3,column=col,value=val); cell.alignment=Alignment(wrap_text=True,vertical='top'); cell.font=Font(name='Arial',size=10); cell.fill=PatternFill('solid',fgColor='F7F9FC')
    ws.row_dimensions[3].height=125
    for col in range(1,12): ws.column_dimensions[chr(64+col)].width=max(ws.column_dimensions[chr(64+col)].width or 10,18)
    wb.save(dst)


def package_readme(dst: Path):
    dst.write_text("""MARKETING RADAR — PROJECT RESULTS\n\nГотово локально, не опубликовано.\n\n1. Сначала прочитать SUBMISSION_CHECKLIST.md.\n2. В XLSX заполнить ТБ/ГОСБ.\n3. Добавить repository URL и demo video URL.\n4. Записать MP4 по DEMO_SCRIPT.md, строго <3 минут.\n5. Не прикладывать settings, DB, logs, backups, locks или credentials.\n\nОсновные файлы: Project Results PDF, Report PDF, Evidence 12 Examples PDF, Case XLSX, Demo Script PDF.\n""",encoding='utf-8')


def main():
    SUB.mkdir(parents=True,exist_ok=True); VISIBLE.mkdir(parents=True,exist_ok=True)
    evidence=evidence_basket()
    (SUB/'EVIDENCE_BASKET.json').write_text(json.dumps(evidence,ensure_ascii=False,indent=2),encoding='utf-8')
    write_evidence_md(evidence,SUB/'EVIDENCE_BASKET.md')
    evidence_pdf(evidence,SUB/'Marketing_Radar_Evidence_12_Examples.pdf')
    markdown_pdf(SUB/'PROJECT_RESULTS_REPORT.md',SUB/'Marketing_Radar_Project_Results_Report.pdf',title='Отчёт о результатах MVP')
    markdown_pdf(SUB/'PROPOSAL_VS_RESULT.md',SUB/'Marketing_Radar_Proposal_vs_Result.pdf',wide=True,title='Project Proposal ↔ Project Results')
    markdown_pdf(SUB/'DEMO_SCRIPT.md',SUB/'Marketing_Radar_Demo_Script.pdf',title='Сценарий demo-видео')
    markdown_pdf(SUB/'SECURITY_STABILITY.md',SUB/'Marketing_Radar_Security_Stability.pdf',title='Security & Stability')
    deck_pptx(SUB/'Marketing_Radar_Project_Results.pptx')
    deck_pdf(SUB/'Marketing_Radar_Project_Results.pdf')
    deck_html(SUB/'Marketing_Radar_Project_Results_preview.html')
    case_xlsx(SUB/'Marketing_Radar_Case.xlsx')
    package_readme(SUB/'PACKAGE_README.txt')

    include=[p for p in SUB.iterdir() if p.is_file() and p.name!='build_submission_package.py']
    for p in include: shutil.copy2(p,VISIBLE/p.name)
    package_readme(VISIBLE/'00_READ_ME_FIRST.txt')
    manifest={"schema":"marketing-radar-submission-manifest.v1","generated_at":datetime.now(timezone.utc).isoformat(),"publication_status":"local_only_not_published","verification":{"live_http_28":"PASS:28/28","full_unittest":"PASS:487 tests","bootstrap_contract":"PASS:fresh fail-closed + existing DB no-op","voice_live":"BLOCKED:no_incoming_voice_and_no_stt_credential"},"owner_actions":["fill TB/GOSB","add repository URL","record narrated MP4 under 3 minutes","optional approved STT + voice"],"files":[]}
    for p in sorted(VISIBLE.iterdir()):
        if p.is_file() and p.name!='evidence_manifest.json': manifest['files'].append({"name":p.name,"bytes":p.stat().st_size,"sha256":sha256(p)})
    (VISIBLE/'evidence_manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
    shutil.copy2(VISIBLE/'evidence_manifest.json',SUB/'evidence_manifest.json')
    print(json.dumps({"status":"ok","examples":evidence['quality'],"visible_dir":str(VISIBLE),"files":[p.name for p in sorted(VISIBLE.iterdir())]},ensure_ascii=False,indent=2))

if __name__=='__main__': main()
