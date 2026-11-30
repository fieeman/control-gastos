"""App de control de gastos: notas y categorías, ingresos/gastos manuales, balance mensual y chat con el LLM.

Corre en Docker (servicio `app` del compose) y se abre en http://localhost:8501.
Lee y escribe la BD de gastos con el mismo usuario que el pipeline (GASTOS_DB_*).
"""
from __future__ import annotations

import math
import os
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import altair as alt
import pandas as pd
import psycopg
import streamlit as st
from psycopg.types.numeric import FloatLoader

from asistente import Asistente

TZ_LOCAL = ZoneInfo("America/Lima")
# Paleta categórica validada (slots 1 y 2): el color sigue a la entidad en todos los gráficos
COLOR_INGRESOS = "#2a78d6"
COLOR_GASTOS = "#eb6834"
COLOR_SALDO = "#1baf7a"   # slot 3
COLOR_DEUDA = "#eda100"   # slot 4
DIRECCION = {"cargo": "Gasto", "abono": "Ingreso"}
OPERACIONES = {
    "consumo_tarjeta": "Consumo con tarjeta",
    "yapeo_plin_enviado": "Yape/Plin enviado",
    "transferencia_enviada": "Transferencia enviada",
    "pago_servicio": "Pago de servicio",
    "retiro_efectivo": "Retiro de efectivo",
    "debito_automatico": "Débito automático",
    "comision": "Comisión",
    "yapeo_plin_recibido": "Yape/Plin recibido",
    "transferencia_recibida": "Transferencia recibida",
    "abono": "Abono",
    "extorno": "Extorno",
    "pago_tarjeta_propia": "Pago de tarjeta propia",
    "transferencia_propia": "Transferencia entre mis cuentas",
    "otro": "Otro",
}
# Cuándo cuenta un gasto en el Balance (columna vista de v_balance_por_vista) y el filtro equivalente en v_movimientos
VISTAS = {"devengado": "Cuando compras", "caja": "Cuando pagas (flujo de caja)"}
FILTRO_VISTA = {"devengado": "NOT excluir_balance", "caja": "cuenta_en_caja"}
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://host.docker.internal:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen3:14b")

st.set_page_config(page_title="Control de gastos", page_icon=":material/savings:", layout="wide")


# --------------------------------------------------------------------------- BD
@st.cache_resource
def _conexion() -> psycopg.Connection:
    # Por separado y no como URL: la contraseña puede tener caracteres como '@'
    conn = psycopg.connect(
        host=os.environ.get("GASTOS_DB_HOST", "postgres"), dbname=os.environ["GASTOS_DB_NAME"],
        user=os.environ["GASTOS_DB_USER"], password=os.environ["GASTOS_DB_PASSWORD"], autocommit=True,
    )
    conn.adapters.register_loader("numeric", FloatLoader)  # pandas trabaja mejor con float que con Decimal
    return conn


def conexion() -> psycopg.Connection:
    conn = _conexion()
    if conn.closed or conn.broken:  # p. ej. después de reiniciar Postgres
        _conexion.clear()
        conn = _conexion()
    return conn


def consultar(sql: str, params: dict | tuple = ()) -> pd.DataFrame:
    with conexion().cursor() as cur:
        cur.execute(sql, params)
        return pd.DataFrame(cur.fetchall(), columns=[d.name for d in cur.description])


@st.cache_data(ttl=600)
def categorias() -> dict[str, str]:
    df = consultar("SELECT codigo, nombre FROM categoria ORDER BY nombre")
    return dict(zip(df["codigo"], df["nombre"]))


def medios_pago() -> dict[int, str]:
    df = consultar("""
        SELECT id, COALESCE(alias, entidad || ' ' || tipo
               || CASE WHEN ultimos_digitos <> '' THEN ' *' || ultimos_digitos ELSE '' END) AS nombre
        FROM medio_pago ORDER BY nombre""")
    return dict(zip(df["id"], df["nombre"]))


def saldo_inicial() -> pd.Series | None:
    df = consultar("SELECT mes, monto_pen, nota, origen FROM saldo_inicial ORDER BY mes DESC LIMIT 1")
    return None if df.empty else df.iloc[0]


def meses_con_datos() -> list:
    df = consultar("SELECT DISTINCT date_trunc('month', fecha_local)::date AS mes FROM v_movimientos ORDER BY 1 DESC")
    return df["mes"].tolist()


def _texto(valor) -> str | None:
    """Normaliza lo que devuelve data_editor (None, NaN o '') a None."""
    if valor is None or (isinstance(valor, float) and math.isnan(valor)):
        return None
    valor = str(valor).strip()
    return valor or None


def aviso(mensaje: str) -> None:
    """Muestra el mensaje después del st.rerun() que sigue a guardar."""
    st.session_state["aviso"] = mensaje


def mostrar_aviso() -> None:
    if mensaje := st.session_state.pop("aviso", None):
        st.success(mensaje)


def soles(valor: float) -> str:
    return f"S/ {valor:,.2f}"


def avisar_si_no_llegan_correos() -> None:
    """Si el DAG deja de traer correos (p. ej. venció el token de Gmail), Airflow no avisa por su cuenta."""
    ultimo = consultar("SELECT max(ingestado_en) AS ultimo FROM correo_raw")["ultimo"].iloc[0]
    if pd.notna(ultimo) and datetime.now(TZ_LOCAL) - ultimo > timedelta(days=2):
        st.sidebar.warning(f"No llegan correos nuevos desde el {ultimo.astimezone(TZ_LOCAL):%d/%m/%Y %H:%M}. "
                           "Revisa el DAG control_gastos en Airflow (¿venció el token de Gmail?).",
                           icon=":material/mail_off:")


# --------------------------------------------------------------------------- páginas
def pagina_movimientos() -> None:
    st.header("Movimientos")
    mostrar_aviso()
    meses = meses_con_datos()
    if not meses:
        st.info("Todavía no hay movimientos.")
        return
    cats = categorias()

    c1, c2, c3, c4 = st.columns([1, 1, 2, 2], vertical_alignment="bottom")
    mes = c1.selectbox("Mes", meses, format_func=lambda d: d.strftime("%m/%Y"))
    tipo = c2.selectbox("Tipo", ["Todos", *DIRECCION.values()])
    filtro_ops = c3.multiselect("Operación", list(OPERACIONES), format_func=OPERACIONES.get)
    filtro_cats = c4.multiselect("Categorías", list(cats), format_func=cats.get)
    c5, c6 = st.columns([5, 1], vertical_alignment="bottom")
    texto = c5.text_input("Buscar", placeholder="Comercio, persona, descripción o nota")
    solo_revisar = c6.toggle("Solo por revisar")

    condiciones = ["date_trunc('month', fecha_local)::date = %(mes)s"]
    direccion = next((k for k, v in DIRECCION.items() if v == tipo), None)
    if direccion:
        condiciones.append("direccion = %(direccion)s")
    if filtro_ops:
        condiciones.append("tipo_operacion = ANY(%(ops)s)")
    if filtro_cats:
        condiciones.append("categoria = ANY(%(cats)s)")
    if texto:
        condiciones.append("concat_ws(' ', contraparte, descripcion, nota) ILIKE %(texto)s")
    if solo_revisar:
        condiciones.append("requiere_revision")
    df = consultar(f"""
        SELECT id, fecha_local, direccion, tipo_operacion, monto, moneda, monto_pen, categoria, medio_pago,
               contraparte, descripcion, nota, excluir_balance, requiere_revision, origen
        FROM v_movimientos WHERE {' AND '.join(condiciones)}
        ORDER BY fecha_local DESC""",
        {"mes": mes, "direccion": direccion, "ops": filtro_ops, "cats": filtro_cats, "texto": f"%{texto}%"})
    if df.empty:
        st.info("No hay movimientos con esos filtros.")
        return
    df["direccion"] = df["direccion"].map(DIRECCION)
    df["tipo_operacion"] = df["tipo_operacion"].map(lambda o: OPERACIONES.get(o, o))

    contados = df[~df["excluir_balance"]]
    st.caption(
        f"{len(df)} movimientos · gastos {soles(contados.loc[contados['direccion'] == 'Gasto', 'monto_pen'].sum())}"
        f" · ingresos {soles(contados.loc[contados['direccion'] == 'Ingreso', 'monto_pen'].sum())}"
        " · Edita categoría, nota, excluir o revisar y pulsa Guardar."
    )

    clave = f"mov_{mes}_{tipo}_{','.join(filtro_ops)}_{','.join(filtro_cats)}_{texto}_{solo_revisar}"
    editado = st.data_editor(
        df,
        key=clave,
        hide_index=True,
        width="stretch",
        column_order=["fecha_local", "direccion", "tipo_operacion", "monto", "moneda", "monto_pen", "categoria", "contraparte",
                      "descripcion", "nota", "excluir_balance", "requiere_revision", "medio_pago", "origen"],
        disabled=["fecha_local", "direccion", "tipo_operacion", "monto", "moneda", "monto_pen", "medio_pago", "contraparte",
                  "descripcion", "origen"],
        column_config={
            "fecha_local": st.column_config.DatetimeColumn("Fecha", format="DD/MM/YY HH:mm"),
            "direccion": st.column_config.TextColumn("Tipo"),
            "tipo_operacion": st.column_config.TextColumn("Operación"),
            "monto": st.column_config.NumberColumn("Monto", format="%.2f"),
            "moneda": st.column_config.TextColumn("Mon."),
            "monto_pen": st.column_config.NumberColumn("S/", format="%.2f"),
            "categoria": st.column_config.SelectboxColumn("Categoría", options=list(cats), required=True),
            "contraparte": st.column_config.TextColumn("Contraparte"),
            "descripcion": st.column_config.TextColumn("Descripción"),
            "nota": st.column_config.TextColumn("Nota", max_chars=500, width="large"),
            "excluir_balance": st.column_config.CheckboxColumn(
                "Excluir", help="No cuenta en el balance: transferencias entre tus cuentas, pagos de tarjeta..."),
            "requiere_revision": st.column_config.CheckboxColumn(
                "Revisar", help="Marcado por la validación automática. Desmárcalo cuando lo hayas revisado."),
            "medio_pago": st.column_config.TextColumn("Medio de pago"),
            "origen": st.column_config.TextColumn("Origen"),
        },
    )

    cambios = []
    for (_, antes), (_, despues) in zip(df.iterrows(), editado.iterrows()):
        cambio = {"id": int(antes["id"])}
        if despues["categoria"] != antes["categoria"]:
            cambio["categoria_manual"] = despues["categoria"]
        if _texto(despues["nota"]) != _texto(antes["nota"]):
            cambio["nota"] = _texto(despues["nota"])
        for col in ("excluir_balance", "requiere_revision"):
            if bool(despues[col]) != bool(antes[col]):
                cambio[col] = bool(despues[col])
        if len(cambio) > 1:
            cambios.append(cambio)

    if st.button(f"Guardar cambios ({len(cambios)})", type="primary", disabled=not cambios):
        conn = conexion()
        with conn.transaction(), conn.cursor() as cur:
            for cambio in cambios:
                columnas = [c for c in cambio if c != "id"]
                cur.execute(
                    f"UPDATE movimiento SET {', '.join(f'{c} = %({c})s' for c in columnas)} WHERE id = %(id)s",
                    cambio)
        del st.session_state[clave]
        aviso(f"Se guardaron {len(cambios)} movimientos.")
        st.rerun()


def pagina_registrar() -> None:
    st.header("Registrar ingreso o gasto")
    mostrar_aviso()
    st.caption("Para lo que no llega por correo: sueldo, ingresos o gastos en efectivo, depósitos en Tyba, etc. Si "
               "el depósito ya llegó por correo (por ejemplo, el abono del sueldo en BCP), no lo registres otra vez: "
               "búscalo en Movimientos y agrégale una nota.")
    cats = categorias()
    medios = medios_pago()

    tipo = st.radio("Tipo", ["Ingreso", "Gasto", "Ahorro o inversión"], horizontal=True,
                    help="Ahorro o inversión (Tyba, por ejemplo): sale de tu cuenta pero no es un gasto. No cuenta "
                         "en el balance, sí en el saldo de la cuenta de hoy.")
    ahorro = tipo == "Ahorro o inversión"
    opciones_cat = (["ingresos"] if tipo == "Ingreso" else ["transferencias"] if ahorro
                    else [c for c in cats if c != "ingresos"])
    with st.form("manual", clear_on_submit=True):
        c1, c2, c3, c4 = st.columns(4)
        fecha = c1.date_input("Fecha", value=datetime.now(TZ_LOCAL).date(), format="DD/MM/YYYY")
        hora = c2.time_input("Hora", value=time(12, 0))
        monto = c3.number_input("Monto", min_value=0.0, step=10.0, format="%.2f")
        moneda = c4.selectbox("Moneda", ["PEN", "USD"])
        c5, c6 = st.columns(2)
        categoria = c5.selectbox("Categoría", opciones_cat, format_func=cats.get,
                                 disabled=len(opciones_cat) == 1)
        medio = c6.selectbox("Cuenta de donde sale" if ahorro else "Cuenta o medio de pago (opcional)",
                             [None, *medios],
                             format_func=lambda i: "Ninguno / efectivo" if i is None else medios[i])
        descripcion = st.text_input("Descripción",
                                    placeholder="Sueldo de octubre" if tipo == "Ingreso"
                                    else "Ahorro en Tyba" if ahorro else "Almuerzo en efectivo")
        nota = st.text_area("Nota (opcional)")
        enviado = st.form_submit_button("Guardar", type="primary")

    if enviado:
        if monto <= 0 or not descripcion.strip():
            st.error("Completa el monto y la descripción.")
        elif ahorro and medio is None:
            st.error("Elige la cuenta de donde salió el ahorro.")
        else:
            operacion = "abono" if tipo == "Ingreso" else "transferencia_propia" if ahorro else "otro"
            with conexion().cursor() as cur:
                cur.execute("""
                    INSERT INTO movimiento (origen, medio_pago_id, tipo_operacion, direccion, monto, moneda,
                                            fecha_operacion, categoria_manual, descripcion, nota, excluir_balance)
                    VALUES ('manual', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (medio, operacion, "abono" if tipo == "Ingreso" else "cargo",
                     round(monto, 2), moneda, datetime.combine(fecha, hora, tzinfo=TZ_LOCAL), categoria,
                     descripcion.strip(), _texto(nota), ahorro))
            aviso(f"{tipo} de {moneda} {monto:,.2f} registrado.")
            st.rerun()

    seccion_saldo_inicial()

    st.subheader("Registrados a mano")
    df = consultar("""
        SELECT id, fecha_local, direccion, monto, moneda, categoria, descripcion, nota, false AS eliminar
        FROM v_movimientos WHERE origen = 'manual' ORDER BY fecha_local DESC""")
    if df.empty:
        st.caption("Aún no registraste nada a mano.")
        return
    df["direccion"] = df["direccion"].map(DIRECCION)
    editado = st.data_editor(
        df, key="manuales", hide_index=True, width="stretch",
        column_order=["eliminar", "fecha_local", "direccion", "monto", "moneda", "categoria", "descripcion", "nota"],
        disabled=["fecha_local", "direccion", "monto", "moneda", "categoria", "descripcion", "nota"],
        column_config={
            "eliminar": st.column_config.CheckboxColumn("Eliminar"),
            "fecha_local": st.column_config.DatetimeColumn("Fecha", format="DD/MM/YY HH:mm"),
            "direccion": "Tipo", "monto": st.column_config.NumberColumn("Monto", format="%.2f"),
            "moneda": "Mon.", "categoria": "Categoría", "descripcion": "Descripción", "nota": "Nota",
        },
    )
    ids = editado.loc[editado["eliminar"], "id"].astype(int).tolist()
    if st.button(f"Eliminar seleccionados ({len(ids)})", disabled=not ids):
        with conexion().cursor() as cur:
            cur.execute("DELETE FROM movimiento WHERE id = ANY(%s) AND origen = 'manual'", (ids,))
        del st.session_state["manuales"]
        aviso(f"Se eliminaron {len(ids)} movimientos.")
        st.rerun()


def seccion_saldo_inicial() -> None:
    st.subheader("Saldo inicial")
    st.caption("El dinero que tenías al empezar un mes. Se toma solo del primer estado de cuenta de tu cuenta "
               "sueldo; si guardas uno a mano (por ejemplo, sumando todas tus cuentas), ese tiene prioridad. El "
               "Balance empieza en ese mes y los meses anteriores no se muestran.")
    actual = saldo_inicial()
    if actual is not None:
        como = ("automático, del primer estado de cuenta" if actual["origen"] == "estado_cuenta"
                else "registrado a mano")
        st.info(f"Saldo inicial: {soles(actual['monto_pen'])} al inicio de {actual['mes'].strftime('%m/%Y')} ({como}).")
        if actual["origen"] == "manual" and st.button("Volver al saldo automático", icon=":material/autorenew:"):
            with conexion().cursor() as cur:
                cur.execute("DELETE FROM saldo_inicial WHERE origen = 'manual'")
                cur.execute("SELECT saldo_inicial_automatico()")
            aviso("Se volvió al saldo inicial automático.")
            st.rerun()
    reales = consultar("""
        SELECT e.desde AS mes, e.tipo_cuenta || ' *' || mp.ultimos_digitos AS cuenta,
               e.saldo_anterior AS al_inicio, e.saldo_final AS al_cierre
        FROM estado_cuenta e JOIN medio_pago mp ON mp.id = e.medio_pago_id ORDER BY e.desde DESC""")
    if not reales.empty:
        st.caption("Saldos según tus estados de cuenta (solo de las cuentas que los envían por correo; suma las "
                   "demás si quieres el total):")
        st.dataframe(reales.assign(mes=pd.to_datetime(reales["mes"]).dt.strftime("%m/%Y")), hide_index=True,
                     column_config={"mes": "Mes", "cuenta": "Cuenta",
                                    "al_inicio": st.column_config.NumberColumn("Al inicio S/", format="%.2f"),
                                    "al_cierre": st.column_config.NumberColumn("Al cierre S/", format="%.2f")})
    meses = sorted(meses_con_datos())
    if not meses:
        return
    indice = meses.index(actual["mes"]) if actual is not None and actual["mes"] in meses else 0
    with st.form("saldo_inicial"):
        c1, c2 = st.columns(2)
        mes = c1.selectbox("Mes desde el que empiezas", meses, index=indice, format_func=lambda d: d.strftime("%m/%Y"))
        monto = c2.number_input("Saldo al inicio de ese mes (S/)", step=100.0, format="%.2f",
                                value=float(actual["monto_pen"]) if actual is not None else 0.0)
        nota = st.text_input("Nota (opcional)", value=(actual["nota"] or "") if actual is not None else "",
                             placeholder="Cuenta sueldo + cuenta corriente + Yape")
        guardar = st.form_submit_button("Guardar saldo inicial", type="primary")
    if guardar:
        conn = conexion()
        with conn.transaction(), conn.cursor() as cur:
            cur.execute("DELETE FROM saldo_inicial")  # uno solo: el punto de partida del balance
            cur.execute("INSERT INTO saldo_inicial (mes, monto_pen, nota) VALUES (%s, %s, %s)",
                        (mes, round(monto, 2), _texto(nota)))
        aviso(f"Saldo inicial guardado: {soles(monto)} al inicio de {mes.strftime('%m/%Y')}.")
        st.rerun()


def seccion_hoy() -> None:
    """Lo que tienes y debes hoy, sin esperar al próximo estado de cuenta (v_saldo_hoy)."""
    hoy = consultar("SELECT * FROM v_saldo_hoy")
    if hoy.empty:
        return
    h = hoy.iloc[0]
    cuentas = consultar("SELECT * FROM v_saldo_hoy_cuentas ORDER BY saldo_pen DESC")
    st.subheader(f"Hoy · {datetime.now(TZ_LOCAL):%d/%m/%Y}")
    *columnas, c2, c3 = st.columns(len(cuentas) + 2)
    for col, (_, c) in zip(columnas, cuentas.iterrows()):
        col.metric(c["cuenta"], soles(c["saldo_pen"]),
                   help=f"Saldo real al {c['al']:%d/%m/%Y} según su estado de cuenta ({soles(c['saldo_al_cierre'])}) "
                        f"+ lo que entró y salió desde entonces ({soles(c['movimientos_pen'])}): correos y "
                        "registros manuales.")
    if pd.notna(h["tarjeta_al"]):
        if pd.notna(h["pago_total_el"]):
            ayuda = (f"Hiciste un pago total el {h['pago_total_el']:%d/%m/%Y}: quedan los consumos desde el día "
                     "anterior (BCP los procesa 1-2 días después y el pago total no los cubre)")
        else:
            ayuda = (f"Facturado al {h['tarjeta_al']:%d/%m/%Y}: {soles(h['facturado_pen'])} − pagado desde entonces: "
                     f"{soles(h['pagado_pen'])} + consumido desde entonces: {soles(h['consumos_pen'])}")
        c2.metric("Deuda VISA", soles(h["deuda_tarjeta_pen"]),
                  help=f"{ayuda}, más {soles(h['cuotas_pen'])} de cuotas por facturar.")
    c3.metric("Neto", soles(h["neto_pen"]),
              help=f"Tus cuentas ({soles(h['saldo_cuentas_pen'])}) − deuda VISA.")
    st.caption("Estimado hasta que llegue el próximo estado de cuenta, que lo corrige. No incluye tus ahorros fuera "
               "de BCP (Tyba) ni otras deudas (Diners).")
    if h["sin_tipo_cambio"]:
        st.warning(f"{int(h['sin_tipo_cambio'])} movimientos en dólares aún no tienen tipo de cambio.")


def pagina_balance() -> None:
    st.header("Balance")
    seccion_hoy()
    vista = st.radio("Contar los gastos", list(VISTAS), format_func=VISTAS.get, horizontal=True,
                     help="Cuando compras: lo pagado con tarjeta de crédito cuenta el día de la compra (una compra "
                          "en cuotas, entera). Cuando pagas: cuenta cuando pagas la tarjeta desde tu cuenta, como "
                          "se mueve tu dinero de verdad.")
    filtro = FILTRO_VISTA[vista]
    balance = consultar("SELECT * FROM v_balance_por_vista WHERE vista = %s ORDER BY mes", (vista,))
    saldo = saldo_inicial()
    if saldo is not None:
        balance = balance[balance["mes"] >= saldo["mes"]]
    if balance.empty:
        st.info("Todavía no hay movimientos.")
        return
    cats = categorias()

    meses = balance["mes"].tolist()[::-1]
    mes = st.selectbox("Mes", meses, format_func=lambda d: d.strftime("%m/%Y"))
    fila = balance[balance["mes"] == mes].iloc[0]
    reales = consultar("SELECT * FROM v_saldo_mensual ORDER BY mes")
    reales["deuda_visa_pen"] = reales["deuda_tarjetas_pen"] + reales["deuda_cuotas_pen"].fillna(0)
    real = reales[reales["mes"] == mes]
    real = real.iloc[0] if not real.empty else None

    def valor(col: str) -> str:
        return soles(real[col]) if real is not None and pd.notna(real[col]) else "—"

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Ingresos", soles(fila["ingresos_pen"]))
    c2.metric("Gastos", soles(fila["gastos_pen"]))
    c3.metric("Balance del mes", soles(fila["balance_pen"]))
    c4.metric("Saldo en cuentas", valor("saldo_cuentas_pen"),
              help="Saldo real al cierre del mes, según el estado de cuenta. '—': ese mes no llegó.")
    ayuda = "Al cierre del ciclo que termina este mes (dólares convertidos a soles)."
    if real is not None and pd.notna(real["deuda_tarjetas_pen"]):
        ayuda += f" Facturado: {valor('deuda_tarjetas_pen')}"
        if pd.notna(real["fecha_limite_pago"]):
            ayuda += f", a pagar hasta el {real['fecha_limite_pago']:%d/%m/%Y}"
        cuotas = 0 if pd.isna(real["deuda_cuotas_pen"]) else real["deuda_cuotas_pen"]
        ayuda += f". Cuotas por facturar: {soles(cuotas)}."
    c5.metric("Deuda VISA", valor("deuda_visa_pen"), help=ayuda)
    if saldo is not None:
        st.caption(f"Desde {saldo['mes'].strftime('%m/%Y')}, el primer mes con el saldo de tus cuentas.")

    if not reales.empty:
        st.subheader("Saldo y deuda al cierre de cada mes")
        if saldo is not None:
            reales = reales[reales["mes"] >= saldo["mes"]]
        datos = reales.melt(id_vars="mes", value_vars=["saldo_cuentas_pen", "deuda_visa_pen"],
                            var_name="serie", value_name="soles").dropna()
        orden = ["Saldo en cuentas", "Deuda VISA"]
        datos["serie"] = datos["serie"].map(dict(zip(["saldo_cuentas_pen", "deuda_visa_pen"], orden)))
        datos["mes"] = pd.to_datetime(datos["mes"]).dt.strftime("%m/%Y")
        grafico = alt.Chart(datos).mark_line(strokeWidth=2, point=alt.OverlayMarkDef(size=64, filled=True)).encode(
            x=alt.X("mes:N", title=None, sort=None, axis=alt.Axis(labelAngle=0)),
            y=alt.Y("soles:Q", title="S/", axis=alt.Axis(format=",.0f")),
            color=alt.Color("serie:N", sort=orden, title=None, legend=alt.Legend(orient="top"),
                            scale=alt.Scale(domain=orden, range=[COLOR_SALDO, COLOR_DEUDA])),
            tooltip=[alt.Tooltip("mes:N", title="Mes"), alt.Tooltip("serie:N", title="Serie"),
                     alt.Tooltip("soles:Q", title="S/", format=",.2f")],
        ).properties(height=260)
        st.altair_chart(grafico, use_container_width=True)
        with st.expander("Ver tabla"):
            tabla = reales.copy()
            tabla["mes"] = pd.to_datetime(tabla["mes"]).dt.strftime("%m/%Y")
            st.dataframe(
                tabla[["mes", "saldo_cuentas_pen", "deuda_tarjetas_pen", "deuda_cuotas_pen", "neto_pen"]],
                hide_index=True,
                column_config={
                    "mes": "Mes",
                    "saldo_cuentas_pen": st.column_config.NumberColumn("Cuentas S/", format="%.2f"),
                    "deuda_tarjetas_pen": st.column_config.NumberColumn("VISA facturado S/", format="%.2f"),
                    "deuda_cuotas_pen": st.column_config.NumberColumn(
                        "Cuotas por facturar S/", format="%.2f",
                        help="Capital de las compras en cuotas que se factura en los meses siguientes"),
                    "neto_pen": st.column_config.NumberColumn("Neto S/", format="%.2f",
                                                              help="Cuentas - toda la deuda VISA"),
                })
    seccion_cuotas(mes)

    if vista == "devengado":
        excluidos = consultar("""
            SELECT count(*) AS n, COALESCE(sum(monto_pen), 0) AS total FROM v_movimientos
            WHERE excluir_balance AND date_trunc('month', fecha_local)::date = %s""", (mes,)).iloc[0]
        if excluidos["n"]:
            st.caption(f"No se cuentan {int(excluidos['n'])} movimientos excluidos ({soles(excluidos['total'])}).")
    else:
        tarjeta = consultar("""
            SELECT COALESCE(sum(monto_pen) FILTER (WHERE direccion = 'cargo'), 0)
                     - COALESCE(sum(monto_pen) FILTER (WHERE tipo_operacion = 'extorno'), 0) AS total
            FROM v_movimientos
            WHERE medio_pago_tipo = 'tarjeta_credito' AND NOT excluir_balance
              AND date_trunc('month', fecha_local)::date = %s""", (mes,)).iloc[0]
        if tarjeta["total"]:
            st.caption(f"Con la tarjeta de crédito gastaste {soles(tarjeta['total'])} este mes: cuenta cuando "
                       "la pagas, como «Pago de tarjeta de crédito».")
    if fila["sin_tipo_cambio"]:
        st.warning(f"{int(fila['sin_tipo_cambio'])} movimientos en dólares aún no tienen tipo de cambio: "
                   "el balance está incompleto.")

    izq, der = st.columns(2)
    with izq:
        st.subheader("Ingresos y gastos por mes")
        datos = balance.melt(id_vars="mes", value_vars=["ingresos_pen", "gastos_pen"],
                             var_name="serie", value_name="soles")
        datos["serie"] = datos["serie"].map({"ingresos_pen": "Ingresos", "gastos_pen": "Gastos"})
        datos["mes"] = pd.to_datetime(datos["mes"]).dt.strftime("%m/%Y")
        orden = ["Ingresos", "Gastos"]
        grafico = alt.Chart(datos).mark_bar(cornerRadiusTopLeft=4, cornerRadiusTopRight=4).encode(
            x=alt.X("mes:N", title=None, sort=None, axis=alt.Axis(labelAngle=0)),
            xOffset=alt.XOffset("serie:N", sort=orden),
            y=alt.Y("soles:Q", title="S/", axis=alt.Axis(format=",.0f")),
            color=alt.Color("serie:N", sort=orden, title=None, legend=alt.Legend(orient="top"),
                            scale=alt.Scale(domain=orden, range=[COLOR_INGRESOS, COLOR_GASTOS])),
            tooltip=[alt.Tooltip("mes:N", title="Mes"), alt.Tooltip("serie:N", title="Serie"),
                     alt.Tooltip("soles:Q", title="S/", format=",.2f")],
        ).properties(width=alt.Step(56), height=300)
        st.altair_chart(grafico)
        with st.expander("Ver tabla"):
            tabla = balance.assign(mes=pd.to_datetime(balance["mes"]).dt.strftime("%m/%Y"))
            st.dataframe(tabla[["mes", "ingresos_pen", "gastos_pen", "balance_pen"]],
                         hide_index=True,
                         column_config={"mes": "Mes",
                                        "ingresos_pen": st.column_config.NumberColumn("Ingresos S/", format="%.2f"),
                                        "gastos_pen": st.column_config.NumberColumn("Gastos S/", format="%.2f"),
                                        "balance_pen": st.column_config.NumberColumn("Balance S/", format="%.2f")})

    with der:
        st.subheader(f"Gastos por categoría · {mes.strftime('%m/%Y')}")
        # Como v_gastos_mensuales, pero con el filtro de la vista; en la de caja el pago de la tarjeta va aparte
        por_cat = consultar(f"""
            SELECT CASE WHEN tipo_operacion = 'pago_tarjeta_propia' THEN 'pago_tarjeta' ELSE categoria END AS categoria,
                   count(*) FILTER (WHERE direccion = 'cargo') AS n_cargos,
                   COALESCE(sum(monto_pen) FILTER (WHERE direccion = 'cargo'), 0)
                     - COALESCE(sum(monto_pen) FILTER (WHERE tipo_operacion = 'extorno'), 0) AS gasto_neto_pen
            FROM v_movimientos
            WHERE {filtro} AND (direccion = 'cargo' OR tipo_operacion = 'extorno')
              AND date_trunc('month', fecha_local)::date = %s
            GROUP BY 1 ORDER BY gasto_neto_pen DESC""", (mes,))
        por_cat = por_cat[por_cat["gasto_neto_pen"] > 0]
        if por_cat.empty:
            st.caption("Sin gastos este mes.")
            return
        por_cat["nombre"] = por_cat["categoria"].map({**cats, "pago_tarjeta": "Pago de tarjeta de crédito"})
        grafico = alt.Chart(por_cat).mark_bar(
            color=COLOR_GASTOS, cornerRadiusTopRight=4, cornerRadiusBottomRight=4, size=14,
        ).encode(
            y=alt.Y("nombre:N", sort="-x", title=None),
            x=alt.X("gasto_neto_pen:Q", title="S/", axis=alt.Axis(format=",.0f")),
            tooltip=[alt.Tooltip("nombre:N", title="Categoría"),
                     alt.Tooltip("gasto_neto_pen:Q", title="S/", format=",.2f"),
                     alt.Tooltip("n_cargos:Q", title="Movimientos")],
        ).properties(height=max(120, 28 * len(por_cat)))
        st.altair_chart(grafico, use_container_width=True)
        with st.expander("Ver tabla"):
            st.dataframe(por_cat[["nombre", "gasto_neto_pen", "n_cargos"]], hide_index=True,
                         column_config={"nombre": "Categoría",
                                        "gasto_neto_pen": st.column_config.NumberColumn("S/", format="%.2f"),
                                        "n_cargos": "Movimientos"})


def seccion_cuotas(mes) -> None:
    """Compras en cuotas pendientes según el último estado de cuenta de la tarjeta que cierra hasta este mes."""
    st.subheader("Cuotas por pagar")
    estado = consultar("""
        SELECT hasta, moneda, deuda_cuotas FROM estado_cuenta
        WHERE tipo = 'tarjeta' AND hasta = (SELECT max(hasta) FROM estado_cuenta
                                            WHERE tipo = 'tarjeta' AND hasta < %s::date + interval '1 month')""",
                       (mes,))
    if estado.empty:
        st.caption("Aún no hay estados de cuenta de la tarjeta hasta este mes.")
        return
    cierre = estado["hasta"].iloc[0]
    cuotas = consultar("SELECT * FROM v_cuotas_por_pagar WHERE cierre = %s ORDER BY fecha_compra", (cierre,))
    proximos = consultar("""
        SELECT mes, sum(monto_pen) AS monto_pen, string_agg(moneda || ' ' || to_char(monto, 'FM999,990.00'), ' + ')
                 AS detalle
        FROM v_cuotas_proximos_meses WHERE cierre = %s GROUP BY mes ORDER BY mes""", (cierre,))
    capital = {r["moneda"]: r["deuda_cuotas"] for _, r in estado.iterrows() if pd.notna(r["deuda_cuotas"])}
    if cuotas.empty and proximos.empty and not any(capital.values()):
        st.caption(f"Sin compras en cuotas pendientes según el estado de cuenta al {cierre:%d/%m/%Y}.")
        return
    partes = [soles(capital["PEN"]) if capital.get("PEN") else None,
              f"US$ {capital['USD']:,.2f}" if capital.get("USD") else None]
    st.caption(f"Según el estado de cuenta al {cierre:%d/%m/%Y}. Capital por facturar: "
               f"{' + '.join(p for p in partes if p) or '—'} (ya cuenta en la deuda VISA). Como gasto, cada compra "
               "contó entera el día que la hiciste; de cada cuota solo cuenta el interés, cuando se factura.")

    izq, der = st.columns(2)
    with izq:
        if cuotas.empty:
            st.caption("Ninguna compra con cuotas restantes en este estado de cuenta.")
        else:
            cuotas["cuota"] = cuotas["numero"].astype(str) + "/" + cuotas["total_cuotas"].astype(str)
            st.dataframe(
                cuotas[["descripcion", "fecha_compra", "moneda", "monto_compra", "cuota", "cuotas_restantes",
                        "cuota_mensual", "por_pagar"]],
                hide_index=True,
                column_config={
                    "descripcion": "Compra",
                    "fecha_compra": st.column_config.DateColumn("Fecha", format="DD/MM/YYYY"),
                    "moneda": "Moneda",
                    "monto_compra": st.column_config.NumberColumn("Monto", format="%.2f"),
                    "cuota": st.column_config.TextColumn("Cuota", help="La facturada en este estado de cuenta"),
                    "cuotas_restantes": "Restantes",
                    "cuota_mensual": st.column_config.NumberColumn("Cuota mensual", format="%.2f",
                                                                   help="Capital + interés"),
                    "por_pagar": st.column_config.NumberColumn(
                        "Por pagar", format="%.2f", help="Aproximado: restantes x cuota mensual (con intereses)"),
                })
    with der:
        if proximos.empty:
            st.caption("El plan del banco no tiene cuotas en los próximos 6 meses.")
        else:
            proximos["mes_txt"] = pd.to_datetime(proximos["mes"]).dt.strftime("%m/%Y")
            grafico = alt.Chart(proximos).mark_bar(
                color=COLOR_DEUDA, cornerRadiusTopLeft=4, cornerRadiusTopRight=4, size=28,
            ).encode(
                x=alt.X("mes_txt:N", title=None, sort=None, axis=alt.Axis(labelAngle=0)),
                y=alt.Y("monto_pen:Q", title="S/", axis=alt.Axis(format=",.0f")),
                tooltip=[alt.Tooltip("mes_txt:N", title="Se factura en"),
                         alt.Tooltip("monto_pen:Q", title="S/", format=",.2f"),
                         alt.Tooltip("detalle:N", title="Detalle")],
            ).properties(height=200, title="Cuotas que se facturan cada mes (plan del banco)")
            st.altair_chart(grafico, use_container_width=True)
            st.caption("Se pagan hasta la fecha límite del mes siguiente.")


def _markdown(texto: str) -> str:
    """Streamlit interpreta '$...$' como LaTeX: 'US$ 15 y US$ 20' se vería roto."""
    return texto.replace("$", r"\$")


def _detalle(sql: str, datos: pd.DataFrame) -> None:
    with st.expander("Ver consulta y datos"):
        st.code(sql, language="sql")
        st.dataframe(datos, hide_index=True)


def pagina_chat() -> None:
    st.header("Chat")
    st.caption(f"Pregunta en español sobre tus movimientos. Responde {OLLAMA_MODEL} en tu PC, consultando la "
               "base en modo solo lectura. Usa también tus notas y respeta lo que marcaste como excluido.")

    conn = conexion()
    asistente: Asistente | None = st.session_state.get("asistente")
    if asistente is None:
        asistente = st.session_state["asistente"] = Asistente(conn, OLLAMA_URL, OLLAMA_MODEL)
        st.session_state["mensajes"] = []
    asistente.conn = conn  # por si la conexión se recreó
    mensajes: list[dict] = st.session_state["mensajes"]

    if mensajes and st.button("Nueva conversación", icon=":material/refresh:"):
        del st.session_state["asistente"]
        st.rerun()

    if not mensajes:
        st.markdown("Por ejemplo: *¿Cuánto gasté este mes?* · *¿En qué categoría gasto más?* · "
                    "*¿Cuánto le yapeé a Maria?* · *¿Cuál es mi balance?* · *¿Y el mes pasado?*")
    for m in mensajes:
        with st.chat_message(m["rol"]):
            st.markdown(_markdown(m["texto"]))
            if m.get("sql"):
                _detalle(m["sql"], m["datos"])

    if not (pregunta := st.chat_input("Escribe tu pregunta")):
        return
    mensajes.append({"rol": "user", "texto": pregunta})
    with st.chat_message("user"):
        st.markdown(_markdown(pregunta))

    with st.chat_message("assistant"):
        try:
            with st.spinner("Consultando tus datos..."):
                consulta = asistente.consultar(pregunta)
            texto = st.write_stream(_markdown(f) for f in asistente.redactar_stream(pregunta, consulta))
            datos = pd.DataFrame(consulta.filas, columns=consulta.columnas)
            _detalle(consulta.sql, datos)
            mensajes.append({"rol": "assistant", "texto": texto.replace(r"\$", "$"),
                             "sql": consulta.sql, "datos": datos})
        except Exception as e:  # noqa: BLE001 - Ollama apagado, SQL que no se pudo corregir...
            texto = f"No pude responder: {e}"
            st.error(texto)
            mensajes.append({"rol": "assistant", "texto": texto})


avisar_si_no_llegan_correos()
st.navigation([
    st.Page(pagina_movimientos, title="Movimientos", icon=":material/receipt_long:", default=True),
    st.Page(pagina_registrar, title="Registrar", icon=":material/add_circle:"),
    st.Page(pagina_balance, title="Balance", icon=":material/bar_chart:"),
    st.Page(pagina_chat, title="Chat", icon=":material/chat:"),
]).run()
