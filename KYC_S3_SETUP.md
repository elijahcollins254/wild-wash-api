# Private S3 storage for KYC ID images

Partner applications require front and back images of a government-issued ID. KYC uploads use the `KycSubmission` model and a dedicated storage backend, so other roles can reuse the same model with a different `verification_type`.

## Create the bucket

Create a general-purpose S3 bucket in the AWS region used by the backend (the default in this project is `eu-north-1`), then configure:

- **Block all public access**.
- **Object Ownership: Bucket owner enforced** (ACLs disabled).
- **Default encryption: SSE-S3**.
- A bucket policy that denies non-TLS requests.

Do not enable static website hosting or public-read ACLs for this bucket. The application stores files under the `kyc/` prefix and generates short-lived signed links for authorized reviewers.

Add a bucket policy to deny insecure transport, replacing the bucket name:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "DenyInsecureTransport",
      "Effect": "Deny",
      "Principal": "*",
      "Action": "s3:*",
      "Resource": [
        "arn:aws:s3:::YOUR_PRIVATE_KYC_BUCKET",
        "arn:aws:s3:::YOUR_PRIVATE_KYC_BUCKET/*"
      ],
      "Condition": {
        "Bool": {
          "aws:SecureTransport": "false"
        }
      }
    }
  ]
}
```

## Grant the backend access

Attach a narrowly scoped IAM policy to the backend's runtime role (for example, its Elastic Beanstalk EC2 instance profile). Avoid long-lived AWS access keys when an instance role is available. Replace the bucket name below:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"],
      "Resource": "arn:aws:s3:::YOUR_PRIVATE_KYC_BUCKET/kyc/*"
    }
  ]
}
```

## Configure the backend

Set these environment variables in the backend deployment environment:

```text
KYC_S3_BUCKET_NAME=YOUR_PRIVATE_KYC_BUCKET
KYC_S3_REGION_NAME=eu-north-1
```

The backend uses its AWS runtime role for credentials. Do not commit credentials or put them in the frontend environment. Without a bucket name, KYC files go to the local `private-media/` directory and the backend logs a warning; configure the bucket before accepting real partner applications.

Apply the database migration after deploying the code:

```powershell
python manage.py migrate
```

The upload endpoint validates both images as JPEG, PNG, or WebP, with a 5 MB maximum per image. The partner registration page optimizes selected photos in the browser to JPEG files of up to 400 KB each before sending the multipart request, reducing the chance of reverse-proxy request-size errors. The source photo can be up to 20 MB in the browser, subject to the 25-megapixel image limit.

Keep the bucket private; KYC images are sensitive personal information and should only be opened by authorized reviewers.
