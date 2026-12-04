-- =============================================================
-- Migration 024 - Tách nhu cầu mẹ (1 MONo MSD -> nhiều kế hoạch nối tiếp)
-- =============================================================
-- Khi mã hàng mới chạy tiếp trên cùng MONo MSD (cùng route / 6 cụm / định mức),
-- admin "tách" kế hoạch A thành kế hoạch B:
--   * B là dòng tPlanMaster mới, MONo = tên MONo hiển thị mới,
--     MesMONo = MONo gốc dưới MSD, DataFromDate = ngày rải chuyền B.
--   * A được chặn DataToDate = ngày tách - 1 và nhu cầu mẹ A = finished.
-- Mọi query đọc MSD dùng ISNULL(MesMONo, MONo) + khoảng [DataFromDate, DataToDate].
-- Kế hoạch thường: cả 3 cột NULL -> giữ nguyên hành vi cũ.

IF COL_LENGTH('app.tPlanMaster', 'MesMONo') IS NULL
    ALTER TABLE app.tPlanMaster ADD MesMONo nvarchar(100) NULL;
GO

IF COL_LENGTH('app.tPlanMaster', 'DataFromDate') IS NULL
    ALTER TABLE app.tPlanMaster ADD DataFromDate date NULL;
GO

IF COL_LENGTH('app.tPlanMaster', 'DataToDate') IS NULL
    ALTER TABLE app.tPlanMaster ADD DataToDate date NULL;
GO

IF COL_LENGTH('app.tPlanMaster', 'SplitFromPlan_guid') IS NULL
    ALTER TABLE app.tPlanMaster ADD SplitFromPlan_guid uniqueidentifier NULL;
GO

IF NOT EXISTS (SELECT 1 FROM sys.check_constraints WHERE name = 'CK_tPlanMaster_DataWindow')
    ALTER TABLE app.tPlanMaster ADD CONSTRAINT CK_tPlanMaster_DataWindow
        CHECK (DataFromDate IS NULL OR DataToDate IS NULL OR DataFromDate <= DataToDate);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'IX_tPlanMaster_MesMONo' AND object_id = OBJECT_ID('app.tPlanMaster'))
    CREATE INDEX IX_tPlanMaster_MesMONo ON app.tPlanMaster(MesMONo);
GO

PRINT 'Migration 024 applied - demand split (MesMONo + data window).';
GO
