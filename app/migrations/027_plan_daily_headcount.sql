-- =============================================================
-- Migration 027 - Lao động thực tế theo kế hoạch × ngày (TV-1, tính OWE)
-- =============================================================
-- Nhập từ nút "lao động" trên TV-1. Khi có dòng cho (kế hoạch, ngày) thì OWE ngày đó
-- dùng số này (CN trực tiếp + gián tiếp) thay cho LĐ định biên. Xoá dòng = về định biên.
-- Chỉ ghi APP_DB.

IF OBJECT_ID('app.tPlanDailyHeadcount', 'U') IS NULL
CREATE TABLE app.tPlanDailyHeadcount (
    PlanMaster_guid uniqueidentifier NOT NULL,
    ShtDate         date             NOT NULL,
    MONo            nvarchar(100)    NOT NULL,   -- MONo app lúc nhập (tra cứu / đối chiếu)
    Headcount       smallint         NOT NULL,
    UpdatedAt       datetime2(0)     NOT NULL CONSTRAINT DF_tPlanDailyHeadcount_UpdatedAt DEFAULT SYSDATETIME(),
    UpdatedBy       nvarchar(50)     NULL,
    CONSTRAINT PK_tPlanDailyHeadcount PRIMARY KEY (PlanMaster_guid, ShtDate),
    CONSTRAINT CK_tPlanDailyHeadcount_Headcount CHECK (Headcount > 0 AND Headcount <= 500)
);
GO
