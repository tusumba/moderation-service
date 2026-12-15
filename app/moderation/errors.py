from tusumba_common import ApiError


def application_already_processed() -> ApiError:
    # #18106, ошибка 6.1 и п. 5.2: клиент заново запрашивает карточку с актуальным статусом
    return ApiError(409, "application_already_processed", "Заявка уже обработана.")


def complaint_already_processed() -> ApiError:
    # #18107, ошибка 6.1: решение уже принято или жалоба уже на дополнительной проверке
    return ApiError(409, "complaint_already_processed", "Жалоба уже обработана.")


def log_entry_not_found() -> ApiError:
    # #18108, ошибка 6.3
    return ApiError(404, "log_entry_not_found", "Не удалось открыть детали действия.")
