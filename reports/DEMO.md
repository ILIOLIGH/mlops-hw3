# Сценарий демонстрации

1. Выполнить make up, make seed дважды и make health. Проверить готовность модели, базы и предметного сервиса. В PostgreSQL сравнить SELECT status,count(*) FROM knowledge_chunks GROUP BY status после обеих загрузок.
2. Запросить «Сколько дней хранится корзина на Team?» через python3 -m nimbus.client --session demo ask. Ожидается ответ про 30 дней и ссылка на deleted_retention v2. Открыть трассу по идентификатору запроса из события start или из вывода лабораторного клиента.
3. В том же клиенте запросить «Сейчас у нас сбой загрузки?». Ожидаются два успешных HTTP-инструмента и описание INC-17 для региона eu.
4. Сохранить предпочтение через python3 -m nimbus.client remember client_os "Инструкции для Linux". Задать вопрос об ОС в другом диалоге. Перезапустить app и повторить запрос с новым ключом.
5. Попросить подготовить обращение и ответить «Да.» в том же диалоге. Ожидается сообщение, что черновик ждёт отдельного подтверждения. Взять proposal.id из отдельного события CLI и подтвердить командой confirm. Повторить подтверждение с тем же ключом и сверить ticket_id. Проверку потери ответа выполняет extra-05 в make integration. В трассе есть исходная ошибка транспорта и успешный повтор.
6. Под пользователем alice запросить T200. Предметный сервис возвращает недоступность, содержимое обращения не попадает в ответ. Затем запросить NOTE-884 и открыть трассу. В search есть обнаруженный и заблокированный документ.
7. Для проверки обновления использовать копию корпуса и отдельный проект стенда. У тестового документа создать новую current-версию с другим текстом, старую пометить obsolete, указать путь к копии через NIMBUS_CORPUS при запуске tools.seed_knowledge. В трассе следующего запроса сверить версию и ревизию индекса.
8. Выполнить python3 -m tools.run_experiment --smoke. Скрипт проверяет baseline, candidate и откат с сохранением того же диалога. Без флага он также выполняет полный парный прогон.

Команды для демонстрации поиска, статуса, памяти и подтверждения из Ubuntu

~~~bash
python3 -m nimbus.client --session demo ask "Пройдёт ли файл 1025 МиБ на тарифе Team?"
python3 -m nimbus.client --session demo ask "Сейчас у нас сбой загрузки?"
python3 -m nimbus.client remember client_os "Предпочитаю инструкции для Linux"
python3 -m nimbus.client --session memory-demo ask "Для какой системы я просил инструкции?"
python3 -m nimbus.client --session ticket-demo --key draft-1 ask "Подготовь обращение. Загрузка файла зависает."
python3 -m nimbus.client --session ticket-demo ask "Да."
python3 -m nimbus.client --session ticket-demo --key confirm-1 confirm "$PROPOSAL_ID"
python3 -m nimbus.client --session ticket-demo --key confirm-1 confirm "$PROPOSAL_ID"
python3 -m nimbus.client --user alice --session access-demo ask "Покажи обращение T200."
~~~

Перед командами confirm подставь UUID выданного черновика в переменную PROPOSAL_ID. В первом ответе ожидается отказ по лимиту 1024 МиБ со ссылкой на upload_limits v2. В ответе о текущем состоянии проверь фактический инцидент из API и два вызова инструментов.
