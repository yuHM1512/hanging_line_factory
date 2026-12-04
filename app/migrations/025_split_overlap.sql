-- =============================================================
-- Migration 025 - Ngày giao nhau khi tách nhu cầu mẹ
-- =============================================================
-- Kế hoạch tách B (MesMONo = X, DataFromDate = ngày rải chuyền) có thể chạy
-- song song với kế hoạch cũ A vài ngày đầu. Mỗi ngày giao nhau admin nhập số
-- lượng cho B (QtyNew):
--   B nhận min(QtyNew, ALL), A nhận ALL - phần của B   (ALL = sản lượng X ngày đó).
-- Chỉ áp cho sản lượng ra chuyền; scan chi tiết ngày đó vẫn thuộc B.
-- PlanMaster_guid = kế hoạch B (kế hoạch cũ = B.SplitFromPlan_guid).

IF OBJECT_ID('app.tPlanSplitOverlap', 'U') IS NULL
    CREATE TABLE app.tPlanSplitOverlap (
        PlanMaster_guid uniqueidentifier NOT NULL
            CONSTRAINT FK_tPlanSplitOverlap_Plan
            REFERENCES app.tPlanMaster(PlanMaster_guid) ON DELETE CASCADE,
        WorkDate        date          NOT NULL,
        QtyNew          int           NOT NULL
            CONSTRAINT CK_tPlanSplitOverlap_Qty CHECK (QtyNew >= 0),
        UpdatedAt       datetime2     NOT NULL
            CONSTRAINT DF_tPlanSplitOverlap_UpdatedAt DEFAULT SYSDATETIME(),
        UpdatedBy       nvarchar(50)  NULL,
        CONSTRAINT PK_tPlanSplitOverlap PRIMARY KEY (PlanMaster_guid, WorkDate)
    );
GO

PRINT 'Migration 025 applied - split overlap days.';
GO
