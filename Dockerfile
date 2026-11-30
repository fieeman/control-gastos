FROM apache/airflow:3.3.2

# Se reinstala la misma versión de Airflow junto a los requisitos para que pip
# no la actualice/rompa por accidente (práctica recomendada en la doc oficial).
COPY requirements.txt /requirements.txt
RUN pip install --no-cache-dir "apache-airflow==${AIRFLOW_VERSION}" -r /requirements.txt
