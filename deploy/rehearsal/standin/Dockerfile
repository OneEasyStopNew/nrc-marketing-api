# Stand-in for the marketing-api image in the cutover rehearsal only. It answers the same probes
# and runs the same commands the chart uses (uvicorn CMD, python -m ..., alembic upgrade head),
# so the rehearsal exercises the deploy, not the app. Never pushed anywhere.
FROM busybox:1.37.0@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec
# Which release this image plays: old, migration-fails, never-ready, good, good-2.
ARG VARIANT=good
ENV VARIANT=$VARIANT
COPY serve python alembic /usr/local/bin/
RUN chmod 0755 /usr/local/bin/serve /usr/local/bin/python /usr/local/bin/alembic \
    && mkdir -p /www \
    && echo ok > /www/livez \
    && echo "$VARIANT" > /www/whoami \
    && if [ "$VARIANT" != never-ready ]; then echo ok > /www/readyz; fi
USER 10001
EXPOSE 8000
CMD ["/usr/local/bin/serve"]
