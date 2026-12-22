-- =============================================================
-- Migration 029 - Doanh thu CM (USD) Bravo8 theo ngày (TV tổng)
-- =============================================================
-- Bản sao từ general-dept GET /api/hanging-output/cm-daily (bảng cm_daily), app tự lấy lúc 9h sáng
-- (app/cm_revenue.py). Mỗi dòng = 1 cụm tổ Bravo ("2/2,8/2") × mã hàng trong 1 ngày.
-- Mỗi lần lấy thay toàn bộ dòng của ngày đó. Chỉ ghi APP_DB.

IF OBJECT_ID('app.tDailyCmRevenue', 'U') IS NULL
CREATE TABLE app.tDailyCmRevenue (
    Id            int IDENTITY(1,1) NOT NULL CONSTRAINT PK_tDailyCmRevenue PRIMARY KEY,
    ShtDate       date            NOT NULL,
    ToRaw         nvarchar(50)    NULL,        -- "2/2,8/2"
    Tokens        nvarchar(50)    NOT NULL,    -- "2,8" (số tổ trong cụm)
    MaHang        nvarchar(100)   NULL,        -- "TMBDES-363372"
    MaHangRutGon  nvarchar(50)    NULL,        -- "363372"
    CmUsd         decimal(18,3)   NULL,
    SanLuong      decimal(18,2)   NULL,
    SyncedAt      datetime2(0)    NOT NULL CONSTRAINT DF_tDailyCmRevenue_SyncedAt DEFAULT SYSDATETIME()
);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'IX_tDailyCmRevenue_ShtDate'
               AND object_id = OBJECT_ID('app.tDailyCmRevenue'))
CREATE INDEX IX_tDailyCmRevenue_ShtDate ON app.tDailyCmRevenue (ShtDate);
GO
