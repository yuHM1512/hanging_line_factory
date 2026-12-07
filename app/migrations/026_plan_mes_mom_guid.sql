-- =============================================================
-- Migration 026 - Ghim MOM_guid MSD cho kế hoạch (MO bị đổi tên trên MES)
-- =============================================================
-- MES cho sửa tMOM.MONo của MO đang chạy; tRecentWork.MONo ghi tên tại lúc quét
-- nên sau khi đổi tên, scan mới mang tên mới nhưng cùng MOM_guid. App lọc scan theo
-- MesMOMGuid thay vì tên (mes_scope.scope().mo_clause()).
--   * NULL = chưa xác định -> app tự điền lần đầu (MO theo tên MSD hiệu lực:
--     tMOM đúng tên có 1 route, không có thì guid của scan mới nhất mang tên đó).
--   * Kế hoạch tách nhu cầu mẹ dùng guid của MO MSD gốc (chia theo khoảng ngày).
-- Chỉ ghi APP_DB.

IF COL_LENGTH('app.tPlanMaster', 'MesMOMGuid') IS NULL
    ALTER TABLE app.tPlanMaster ADD MesMOMGuid uniqueidentifier NULL;
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'IX_tPlanMaster_MesMOMGuid' AND object_id = OBJECT_ID('app.tPlanMaster'))
    CREATE INDEX IX_tPlanMaster_MesMOMGuid ON app.tPlanMaster(MesMOMGuid);
GO

-- Ca thực tế 07/12/2026: MO của 009 bị đổi tên nhầm thành PL-26-363298-SS27-001 trên MES.
UPDATE app.tPlanMaster
SET MesMOMGuid = 'C77FF239-54D4-491D-8450-691047D36D7F'
WHERE MONo = N'PL-26-351265-SS27-009' AND MesMOMGuid IS NULL;
GO

PRINT 'Migration 026 applied - plan MesMOMGuid.';
GO
