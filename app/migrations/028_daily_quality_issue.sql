-- =============================================================
-- Migration 028 - Vấn đề chất lượng cần giải quyết theo kế hoạch × ngày (TV tổng)
-- =============================================================
-- Nhập từ nút sửa trên từng dòng của TV tổng (/tv/overview).
-- PlanKey = MONo như TV dùng: chuyền treo '#352847', chuyền bệt 'flat:PL-26-...'.
-- Xoá dòng = không còn vấn đề. Chỉ ghi APP_DB.

IF OBJECT_ID('app.tDailyQualityIssue', 'U') IS NULL
CREATE TABLE app.tDailyQualityIssue (
    PlanKey    nvarchar(150)   NOT NULL,
    ShtDate    date            NOT NULL,
    Issue      nvarchar(1000)  NOT NULL,
    UpdatedAt  datetime2(0)    NOT NULL CONSTRAINT DF_tDailyQualityIssue_UpdatedAt DEFAULT SYSDATETIME(),
    UpdatedBy  nvarchar(50)    NULL,
    CONSTRAINT PK_tDailyQualityIssue PRIMARY KEY (PlanKey, ShtDate)
);
GO
