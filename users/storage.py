import logging

from django.conf import settings
from django.core.files.storage import FileSystemStorage


logger = logging.getLogger(__name__)


def kyc_storage():
    if settings.KYC_S3_BUCKET_NAME:
        from storages.backends.s3 import S3Storage

        return S3Storage(
            bucket_name=settings.KYC_S3_BUCKET_NAME,
            region_name=settings.KYC_S3_REGION_NAME,
            default_acl=None,
            file_overwrite=False,
            object_parameters={"ServerSideEncryption": "AES256"},
            querystring_auth=True,
            querystring_expire=300,
        )

    logger.warning(
        "KYC_S3_BUCKET_NAME is unset; KYC documents are being stored on the local filesystem."
    )
    return FileSystemStorage(location=settings.KYC_LOCAL_STORAGE_ROOT)
